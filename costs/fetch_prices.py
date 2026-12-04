# S = 7402
"""Fetch the AWS on-demand prices used by the cost model from the public AWS Price List API.

    .venv/bin/python -m costs.fetch_prices

No AWS account or credentials are needed. Each price is pinned to an SKU, so the model uses the
same product every time; the source URL, the offer file's publication date and the retrieval
time are recorded with it in costs/prices.json. Tiered prices use the first tier. Reserved prices
name the offer term (1-year, no upfront) and are used only in the sensitivity table.
"""
import json
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

OUT = Path(__file__).resolve().parent / "prices.json"
BASE = "https://pricing.us-east-1.amazonaws.com/offers/v1.0/aws"

# name: (service, region or None for global, sku[, reserved offer term code])
SKUS = {
    "alb_hour": ("AWSELB", "ap-south-1", "WJ2MHASNP2ZNKFXX"),
    "alb_lcu_hour": ("AWSELB", "ap-south-1", "HFFD75W4GFXQPHZR"),
    "alb_trust_store_hour": ("AWSELB", "ap-south-1", "85KUR6TVZSMFSKY8"),
    "fargate_arm_vcpu_hour": ("AmazonECS", "ap-south-1", "D8HH737U8NPWA5K7"),
    "fargate_arm_gb_hour": ("AmazonECS", "ap-south-1", "2FMN22NTTSFVP7KR"),
    "rds_pg_t4g_small_multi_az_hour": ("AmazonRDS", "ap-south-1", "G9TBJHECSCYNG22J"),
    "rds_pg_t4g_small_multi_az_ri_1yr_hour": ("AmazonRDS", "ap-south-1", "G9TBJHECSCYNG22J", "G9TBJHECSCYNG22J.4NA7Y494T4"),
    "rds_pg_t4g_large_multi_az_hour": ("AmazonRDS", "ap-south-1", "9F3GBBF4A269Q9AD"),
    "rds_pg_t4g_large_multi_az_ri_1yr_hour": ("AmazonRDS", "ap-south-1", "9F3GBBF4A269Q9AD", "9F3GBBF4A269Q9AD.4NA7Y494T4"),
    "rds_pg_m7g_large_multi_az_hour": ("AmazonRDS", "ap-south-1", "HFNZW7VBD7GQ6C96"),
    "rds_gp3_single_az_gb_month": ("AmazonRDS", "ap-south-1", "3YHNB5S2SA97QTVV"),
    "rds_gp3_multi_az_gb_month": ("AmazonRDS", "ap-south-1", "XM7MWF7WAQDJ997K"),
    "rds_backup_gb_month": ("AmazonRDS", "ap-south-1", "Y968YMT7AT9K4Q77"),
    "rds_backup_hyderabad_gb_month": ("AmazonRDS", "ap-south-2", "YCQEM63UG3EHYMD8"),
    "s3_standard_gb_month": ("AmazonS3", "ap-south-1", "USGUTP2JY23N9GH2"),
    "s3_glacier_ir_gb_month": ("AmazonS3", "ap-south-1", "NRB9DU2F4WWXSP3R"),
    "s3_put_request": ("AmazonS3", "ap-south-1", "UJ844B8DVMQUFJQP"),
    "s3_glacier_ir_put_request": ("AmazonS3", "ap-south-1", "SYQH8DDABTCHME86"),
    "s3_glacier_ir_hyderabad_gb_month": ("AmazonS3", "ap-south-2", "3QCJEWHFJXG7YG8Q"),
    "s3_glacier_ir_put_hyderabad_request": ("AmazonS3", "ap-south-2", "BY6KATPWUZSZAXWT"),
    "data_out_internet_gb": ("AWSDataTransfer", "ap-south-1", "UKQ34C8EAAJUUK8Q"),
    "data_mumbai_to_hyderabad_gb": ("AWSDataTransfer", "ap-south-1", "ND48V2C39XARMPZH"),
    "cw_logs_ingest_gb": ("AmazonCloudWatch", "ap-south-1", "JBQP6QEETS2BK5DQ"),
    "cw_logs_ingest_ia_gb": ("AmazonCloudWatch", "ap-south-1", "3YB7X822BH75JRG8"),
    "cw_logs_storage_gb_month": ("AmazonCloudWatch", "ap-south-1", "M9PG5USRE2QBB6FU"),
    "cw_metric_month": ("AmazonCloudWatch", "ap-south-1", "WJAN9NR7AQ8KWB2U"),
    "cw_alarm_month": ("AmazonCloudWatch", "ap-south-1", "MBFPHE42AKJWSCZH"),
    "public_ipv4_hour": ("AmazonVPC", "ap-south-1", "H6SHSM3KDNNZRM9E"),
    "vpc_interface_endpoint_hour": ("AmazonVPC", "ap-south-1", "RZP4UFE8YBANMG22"),
    "kms_key_month": ("awskms", "ap-south-1", "C7JZRTSGCPF9VEGG"),
    "secret_month": ("AWSSecretsManager", "ap-south-1", "AET58EC77HZBS8AB"),
    "route53_hosted_zone_month": ("AmazonRoute53", None, "KVPGEJE88UW8S779"),
    "ecr_storage_gb_month": ("AmazonECR", "ap-south-1", "WRGBK4S2T45GRPMB"),
    "iot_core_message": ("AWSIoT", "ap-south-1", "S6CGZZJMS22Y6BYG"),
    "iot_core_rule_triggered": ("AWSIoT", "ap-south-1", "7HDW8UWUD7W54NFV"),
    "iot_core_connection_minute": ("AWSIoT", "ap-south-1", "7YFCZ6NU4KQJ8QN5"),
}


def offer_url(service: str, region: str | None) -> str:
    return f"{BASE}/{service}/current/{region}/index.json" if region else f"{BASE}/{service}/current/index.json"


def main():
    retrieved = datetime.now(timezone.utc).isoformat(timespec="seconds")
    offers, out = {}, {}
    for name, (service, region, sku, *term) in SKUS.items():
        url = offer_url(service, region)
        if url not in offers:
            with urllib.request.urlopen(url, timeout=120) as r:
                offers[url] = json.load(r)
        offer = offers[url]
        terms = [offer["terms"]["Reserved"][sku][term[0]]] if term else offer["terms"]["OnDemand"][sku].values()
        dims = [d for t in terms for d in t["priceDimensions"].values() if d["unit"] != "Quantity"]
        first = next(d for d in dims if d.get("beginRange", "0") == "0")
        out[name] = {"usd": float(first["pricePerUnit"]["USD"]), "unit": first["unit"], "description": first["description"],
                     "sku": sku, "usagetype": offer["products"][sku]["attributes"].get("usagetype"),
                     "source": url, "offer_published": offer["publicationDate"], "retrieved": retrieved}
        print(f"{name:40s} {out[name]['usd']:>10} USD/{first['unit']}")
    OUT.write_text(json.dumps({"S": 7402, "prices": out}, indent=2) + "\n")


if __name__ == "__main__":
    main()
