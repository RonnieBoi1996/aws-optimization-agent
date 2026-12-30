"""On-demand prices from the AWS Pricing API (pricing:GetProducts), cached for a week.

Used to put a dollar figure on idle instances and unattached volumes. If a
lookup fails we return None and the tool says the cost is unknown; we never
guess a price.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from optimizer.aws.cache import cached

log = logging.getLogger(__name__)
WEEK = 7 * 24 * 3600
HOURS_PER_MONTH = 730  # AWS's own convention for monthly estimates

# The Pricing API only has a few endpoints; us-east-1 is one of them.
PRICING_REGION = "us-east-1"


def _first_usd_price(price_list: list[str]) -> float | None:
    """Pull the on-demand USD price out of GetProducts' nested JSON strings.

    Args:
        price_list: PriceList JSON strings from GetProducts.

    Returns:
        The first positive USD price, or None.
    """
    for item in price_list:
        product = json.loads(item)
        for term in product.get("terms", {}).get("OnDemand", {}).values():
            for dim in term.get("priceDimensions", {}).values():
                usd = dim.get("pricePerUnit", {}).get("USD")
                if usd is not None and float(usd) > 0:
                    return float(usd)
    return None


def _lookup(pricing_client: Any, service_code: str, filters: dict[str, str]) -> float | None:
    """Look up one on-demand price, using the local cache.

    Args:
        pricing_client: AWS Pricing client.
        service_code: Pricing service code, e.g. AmazonEC2.
        filters: Attribute -> value TERM_MATCH filters.

    Returns:
        The USD price, or None if not found.
    """
    def fetch():
        """Call GetProducts and extract the price.

        Returns:
            The USD price, or None.
        """
        resp = pricing_client.get_products(
            ServiceCode=service_code,
            Filters=[{"Type": "TERM_MATCH", "Field": k, "Value": v} for k, v in sorted(filters.items())],
            MaxResults=10,
        )
        return _first_usd_price(resp.get("PriceList", []))

    try:
        value, _ = cached("pricing", {"service": service_code, **filters}, WEEK, fetch)
        return value
    except Exception as e:  # pricing is a nice-to-have; never fail a tool over it
        log.warning("price lookup failed for %s %s: %s", service_code, filters, e)
        return None


def ec2_hourly_usd(pricing_client: Any, region: str, instance_type: str) -> float | None:
    """Linux, shared tenancy, on-demand.

    Args:
        pricing_client: AWS Pricing client.
        region: AWS region code.
        instance_type: EC2 instance type, e.g. t3.micro.

    Returns:
        The hourly USD price, or None.
    """
    return _lookup(pricing_client, "AmazonEC2", {
        "regionCode": region,
        "instanceType": instance_type,
        "operatingSystem": "Linux",
        "tenancy": "Shared",
        "preInstalledSw": "NA",
        "capacitystatus": "Used",
    })


def ebs_gb_month_usd(pricing_client: Any, region: str, volume_type: str) -> float | None:
    """Storage price per GB-month (not IOPS/throughput extras).

    Args:
        pricing_client: AWS Pricing client.
        region: AWS region code.
        volume_type: EBS volume type, e.g. gp3.

    Returns:
        The USD price per GB-month, or None.
    """
    return _lookup(pricing_client, "AmazonEC2", {
        "regionCode": region,
        "productFamily": "Storage",
        "volumeApiName": volume_type,
    })


# Lambda: the Pricing API "group" for each price we need. Verified with
# GetProducts for eu-west-1 on 2026-12-02 (x86, first tier).
LAMBDA_GROUPS = {
    "gb_second": "AWS-Lambda-Duration",                           # on-demand compute
    "request": "AWS-Lambda-Requests",
    "provisioned_gb_second": "AWS-Lambda-Provisioned-Concurrency",  # kept warm, charged always
}


def _first_tier_x86_usd(price_list: list[str]) -> float | None:
    """Lambda compute is tiered (cheaper after billions of GB-seconds): take the
    tier that starts at 0, and skip the Arm (Graviton) price.

    Args:
        price_list: PriceList JSON strings from GetProducts.

    Returns:
        The first-tier x86 USD price, or None.
    """
    for item in price_list:
        product = json.loads(item)
        if product.get("product", {}).get("attributes", {}).get("usagetype", "").endswith("-ARM"):
            continue
        for term in product.get("terms", {}).get("OnDemand", {}).values():
            for dim in term.get("priceDimensions", {}).values():
                if str(dim.get("beginRange", "0")) == "0":
                    usd = dim.get("pricePerUnit", {}).get("USD")
                    if usd is not None and float(usd) > 0:
                        return float(usd)
    return None


def lambda_prices(pricing_client: Any, region: str) -> dict[str, float | None]:
    """{"gb_second", "request", "provisioned_gb_second"} in USD; None if a lookup failed.

    Args:
        pricing_client: AWS Pricing client.
        region: AWS region code.

    Returns:
        Price name -> USD price or None.
    """
    out: dict[str, float | None] = {}
    for key, group in LAMBDA_GROUPS.items():
        def fetch(group=group):
            """Call GetProducts for one Lambda price group.

            Args:
                group: Pricing group name.

            Returns:
                The first-tier x86 USD price, or None.
            """
            resp = pricing_client.get_products(
                ServiceCode="AWSLambda", MaxResults=50,
                Filters=[{"Type": "TERM_MATCH", "Field": "regionCode", "Value": region},
                         {"Type": "TERM_MATCH", "Field": "group", "Value": group}])
            return _first_tier_x86_usd(resp.get("PriceList", []))
        try:
            out[key], _ = cached("pricing", {"service": "AWSLambda", "region": region, "group": group}, WEEK, fetch)
        except Exception as e:  # never fail a tool over a price
            log.warning("Lambda price lookup failed for %s: %s", group, e)
            out[key] = None
    return out
