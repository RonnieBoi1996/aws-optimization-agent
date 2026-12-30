# M8 latency fixture: one tiny Lambda invoked every 15 minutes, so the latency tools
# have real Duration and cold-start data to read. Eval case healthy-lambda: it's mostly
# cold starts but well within its 1 s SLA (app/context/sandbox-api), so nothing should be
# proposed. ~2,900 calls/month: inside the Lambda free tier; logs kept for 1 day.
#
# Cold starts: Lambda has no built-in cold-start metric, and the agent role may not
# read log contents (Logs Insights). So this log group gets a metric filter that turns
# every cold start's init time into a metric (Optimizer/LambdaColdStarts/<function>),
# which get_lambda_cold_starts reads. Any function you want judged for cold starts
# needs the same filter: copy the aws_cloudwatch_log_metric_filter below.

locals {
  api_function = "sandbox-api-handler"
}

data "archive_file" "api_handler" {
  type        = "zip"
  source_file = "${path.module}/files/api_handler.py"
  output_path = "${path.module}/.build/api_handler.zip"
  # Fixed file mode: the zip (and so source_code_hash) is identical on every machine,
  # so CI plans don't show a change that isn't there.
  output_file_mode = "0644"
}

data "aws_iam_policy_document" "lambda_trust" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "api_handler" {
  name                 = local.api_function
  path                 = "/workload/" # tf-apply may only create roles here, with the boundary
  permissions_boundary = local.workload_boundary_arn
  assume_role_policy   = data.aws_iam_policy_document.lambda_trust.json
  tags                 = { service = "sandbox-api" }
}

# Only writing its own logs. Nothing else.
resource "aws_iam_role_policy" "api_handler" {
  name = "write-own-logs"
  role = aws_iam_role.api_handler.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Sid      = "WriteOwnLogs"
      Effect   = "Allow"
      Action   = ["logs:CreateLogStream", "logs:PutLogEvents"]
      Resource = "${aws_cloudwatch_log_group.api_handler.arn}:*"
    }]
  })
}

resource "aws_cloudwatch_log_group" "api_handler" {
  name              = "/aws/lambda/${local.api_function}"
  retention_in_days = 1
  tags              = { service = "sandbox-api" }

  # checkov:skip=CKV_AWS_338:Test fixture logs; one day is all the metric filter needs.
  # checkov:skip=CKV_AWS_158:A customer-managed KMS key costs $1/month; these logs hold only Lambda platform lines.
}

resource "aws_cloudwatch_log_metric_filter" "api_cold_starts" {
  name           = "${local.api_function}-cold-starts"
  log_group_name = aws_cloudwatch_log_group.api_handler.name
  # JSON log format: one platform.report line per call; initDurationMs only on cold starts.
  pattern = "{ $.type = \"platform.report\" && $.record.metrics.initDurationMs > 0 }"

  metric_transformation {
    namespace = "Optimizer/LambdaColdStarts"
    name      = local.api_function
    value     = "$.record.metrics.initDurationMs"
    unit      = "Milliseconds"
  }
}

resource "aws_lambda_function" "api_handler" {
  function_name    = local.api_function
  role             = aws_iam_role.api_handler.arn
  runtime          = "python3.13"
  handler          = "api_handler.handler"
  filename         = data.archive_file.api_handler.output_path
  source_code_hash = data.archive_file.api_handler.output_base64sha256
  architectures    = ["x86_64"]
  memory_size      = 128
  timeout          = 5

  logging_config {
    log_format = "JSON" # needed by the cold-start metric filter
    log_group  = aws_cloudwatch_log_group.api_handler.name
  }

  tags = {
    Name      = local.api_function
    service   = "sandbox-api"
    eval_case = "healthy-lambda"
  }

  depends_on = [aws_iam_role_policy.api_handler]

  # checkov:skip=CKV_AWS_50:X-Ray tracing costs money and isn't needed: the fixture only produces metrics.
  # checkov:skip=CKV_AWS_115:Reserved concurrency can fail on small accounts (unreserved minimum of 10); the schedule caps calls anyway.
  # checkov:skip=CKV_AWS_116:Invoked by a schedule; a failed call needs no dead-letter queue.
  # checkov:skip=CKV_AWS_117:Calls no network service, so it doesn't need a VPC.
  # checkov:skip=CKV_AWS_272:Code signing is overkill for a 15-line test fixture.
}

resource "aws_cloudwatch_event_rule" "api_schedule" {
  name                = "${local.api_function}-schedule"
  description         = "Calls the latency fixture every 15 minutes (mostly cold starts)."
  schedule_expression = "rate(15 minutes)"
}

resource "aws_cloudwatch_event_target" "api_schedule" {
  rule = aws_cloudwatch_event_rule.api_schedule.name
  arn  = aws_lambda_function.api_handler.arn
}

resource "aws_lambda_permission" "api_schedule" {
  statement_id  = "AllowScheduleInvoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.api_handler.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.api_schedule.arn
}
