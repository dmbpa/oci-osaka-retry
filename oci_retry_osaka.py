"""Oracle Cloud Osaka Always Free A1 retry script.

Run this on a machine you control (your own computer or your own
GitHub Actions runner). The OCI API private key stays on that machine
in ~/.oci/ and is never sent anywhere by this script.

Target: diu-osaka, ap-osaka-1, VM.Standard.A1.Flex 2 OCPU / 12 GB,
100 GB boot volume at 10 VPUs/GB (Balanced, the free default),
Ubuntu 24.04 ARM, public subnet with an ephemeral public IPv4.

Retry policy (60s trial variant, prepared Dec 2026):
- Out of host capacity: wait 60s + 0-15s jitter, retry.
- HTTP 429 / TooManyRequests: back off 600s and step the steady
  interval down for the rest of the run: 60s -> 90s on the first
  429, -> 180s on the second, then stay at 180s. Never keep
  hammering a rate limit.
- HTTP 5xx / network errors: check nothing was created, then wait
  one interval and retry (transient server-side failures).
- Any other API error: stop and report instead of looping.
- Stops immediately if an A1 instance already exists, or if existing
  volumes + 100 GB would exceed the 200 GB free allowance.
"""

import datetime
import json
import os
import random
import sys
import time
import urllib.error
import urllib.request

import oci

INSTANCE_NAME = "diu-osaka"
EXPECTED_REGION = "ap-osaka-1"
UBUNTU_VERSION = "24.04"
ARM_OCPUS = 2
ARM_MEMORY_IN_GBS = 12
BOOT_VOLUME_SIZE_IN_GBS = 100
BOOT_VOLUME_VPUS_PER_GB = 10
RETRY_INTERVAL = 60
RATE_LIMIT_BACKOFF = 600
MAX_TOTAL_VOLUME_GBS = 200
OPEN_PORTS = [22]

def fatal(message):
    """Stop with exit code 2: systemd must not restart-loop on this."""
    print(f"FATAL: {message}", flush=True)
    sys.exit(2)


def publish_attempt(attempt, result, state="pending"):
    """Publish exact attempt count as a public commit status.

    Workflow logs need a logged-in GitHub account even for public
    repos, so the panel/patrol cannot read Attempt #N from logs.
    A commit status (context oci-osaka-retry) is publicly readable
    without auth. Best-effort only: a publish failure must never
    stop or delay retrying beyond one short request.
    """
    token = os.environ.get("GITHUB_TOKEN", "")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    sha = os.environ.get("GITHUB_SHA", "")
    if not (token and repo and sha):
        return
    run_number = os.environ.get("GITHUB_RUN_NUMBER", "?")
    run_id = os.environ.get("GITHUB_RUN_ID", "")
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%H:%M UTC")
    description = f"run#{run_number} attempt#{attempt} {result} {stamp}"[:140]
    payload = {
        "state": state,
        "context": "oci-osaka-retry",
        "description": description,
    }
    if run_id:
        payload["target_url"] = (
            f"https://github.com/{repo}/actions/runs/{run_id}"
        )
    request = urllib.request.Request(
        f"https://api.github.com/repos/{repo}/statuses/{sha}",
        data=json.dumps(payload).encode(),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            response.read()
    except Exception as e:  # noqa: BLE001 - publish must not break retry
        print(f"Attempt status publish failed ({type(e).__name__}); continuing.")


config = oci.config.from_file()
if config.get("region") != EXPECTED_REGION:
    fatal(
        f"Config region is {config.get('region')!r}, expected "
        f"{EXPECTED_REGION!r}. Always Free only works in the home "
        "region; refusing to create anything elsewhere."
    )
COMPARTMENT_ID = config["tenancy"]


def load_ssh_public_key():
    path = config.get("ssh_public_key_file")
    if not path:
        fatal(
            "No SSH public key: add ssh_public_key_file=<path to .pub> "
            "to ~/.oci/config."
        )
    path = os.path.expanduser(path)
    try:
        with open(path, encoding="utf-8-sig") as f:
            key = f.read().strip()
    except OSError as e:
        fatal(f"Cannot read SSH public key file {path}: {e}")
    if not key:
        fatal(f"SSH public key file is empty: {path}")
    if "PRIVATE KEY" in key:
        fatal(f"{path} is a private key; point to the .pub file.")
    if not key.startswith(("ssh-", "ecdsa-", "sk-")):
        fatal(f"{path} does not look like an SSH public key.")
    return key


SSH_PUBLIC_KEY = load_ssh_public_key()


def existing_a1_instances():
    compute = oci.core.ComputeClient(config)
    instances = oci.pagination.list_call_get_all_results(
        compute.list_instances,
        COMPARTMENT_ID,
        retry_strategy=oci.retry.DEFAULT_RETRY_STRATEGY,
    ).data
    return [
        i
        for i in instances
        if i.shape == "VM.Standard.A1.Flex"
        and i.lifecycle_state not in ("TERMINATED", "TERMINATING")
    ]


def check_no_existing_a1():
    found = existing_a1_instances()
    if found:
        states = ", ".join(
            f"{i.display_name}({i.lifecycle_state})" for i in found
        )
        fatal(
            f"Existing A1 instance(s) found: {states}. Stopping to avoid "
            "a duplicate or paid instance."
        )


def check_volume_budget(ad_names):
    storage = oci.core.BlockstorageClient(config)
    retry = oci.retry.DEFAULT_RETRY_STRATEGY
    used = 0
    for ad in ad_names:
        for vol in oci.pagination.list_call_get_all_results(
            storage.list_boot_volumes,
            availability_domain=ad,
            compartment_id=COMPARTMENT_ID,
            retry_strategy=retry,
        ).data:
            if vol.lifecycle_state not in ("TERMINATED", "TERMINATING"):
                used += vol.size_in_gbs or 0
        for vol in oci.pagination.list_call_get_all_results(
            storage.list_volumes,
            compartment_id=COMPARTMENT_ID,
            availability_domain=ad,
            retry_strategy=retry,
        ).data:
            if vol.lifecycle_state not in ("TERMINATED", "TERMINATING"):
                used += vol.size_in_gbs or 0
    print(f"Existing boot+block volume usage: {used} GB")
    if used + BOOT_VOLUME_SIZE_IN_GBS > MAX_TOTAL_VOLUME_GBS:
        fatal(
            f"{used} GB already used; adding {BOOT_VOLUME_SIZE_IN_GBS} GB "
            f"would exceed the {MAX_TOTAL_VOLUME_GBS} GB free allowance."
        )


def get_availability_domains():
    identity = oci.identity.IdentityClient(config)
    ads = identity.list_availability_domains(
        COMPARTMENT_ID, retry_strategy=oci.retry.DEFAULT_RETRY_STRATEGY
    ).data
    if not ads:
        fatal("No availability domains returned for this tenancy.")
    return [ad.name for ad in ads]


def get_ubuntu_arm_image():
    compute = oci.core.ComputeClient(config)
    images = compute.list_images(
        COMPARTMENT_ID,
        operating_system="Canonical Ubuntu",
        operating_system_version=UBUNTU_VERSION,
        shape="VM.Standard.A1.Flex",
        sort_by="TIMECREATED",
        sort_order="DESC",
        retry_strategy=oci.retry.DEFAULT_RETRY_STRATEGY,
    ).data
    images = [i for i in images if i.lifecycle_state == "AVAILABLE"]
    if not images:
        fatal(f"Ubuntu {UBUNTU_VERSION} ARM image not found.")
    return images[0].id


def ensure_network():
    network = oci.core.VirtualNetworkClient(config)
    retry = oci.retry.DEFAULT_RETRY_STRATEGY

    vcns = network.list_vcns(
        COMPARTMENT_ID, display_name="retry-vcn", retry_strategy=retry
    ).data
    if vcns:
        vcn = vcns[0]
        print("Using existing VCN (retry-vcn)")
    else:
        vcn = network.create_vcn(
            oci.core.models.CreateVcnDetails(
                compartment_id=COMPARTMENT_ID,
                display_name="retry-vcn",
                cidr_block="10.0.0.0/16",
            )
        ).data
        print("Created VCN (retry-vcn)")

    gateways = network.list_internet_gateways(
        COMPARTMENT_ID, vcn_id=vcn.id, retry_strategy=retry
    ).data
    enabled = [g for g in gateways if g.is_enabled]
    if enabled:
        ig = enabled[0]
        print("Using existing internet gateway")
    else:
        ig = network.create_internet_gateway(
            oci.core.models.CreateInternetGatewayDetails(
                compartment_id=COMPARTMENT_ID,
                vcn_id=vcn.id,
                display_name="retry-ig",
                is_enabled=True,
            )
        ).data
        print("Created internet gateway")

    route_table = network.get_route_table(
        vcn.default_route_table_id, retry_strategy=retry
    ).data
    rules = list(route_table.route_rules or [])
    default_rules = [r for r in rules if r.destination == "0.0.0.0/0"]
    if not default_rules:
        rules.append(
            oci.core.models.RouteRule(
                destination="0.0.0.0/0", network_entity_id=ig.id
            )
        )
        network.update_route_table(
            vcn.default_route_table_id,
            oci.core.models.UpdateRouteTableDetails(route_rules=rules),
        )
        print("Added default route via internet gateway")
    elif not any(r.network_entity_id == ig.id for r in default_rules):
        fatal(
            "Default route 0.0.0.0/0 points somewhere other than the "
            "internet gateway; fix the retry-vcn route table manually."
        )

    subnets = network.list_subnets(
        COMPARTMENT_ID,
        vcn_id=vcn.id,
        display_name="retry-subnet",
        retry_strategy=retry,
    ).data
    if subnets:
        subnet = subnets[0]
        print("Using existing subnet (retry-subnet)")
        if subnet.prohibit_public_ip_on_vnic:
            fatal(
                "Existing retry-subnet prohibits public IPs; delete or "
                "rename it so a public subnet can be created."
            )
    else:
        subnet = network.create_subnet(
            oci.core.models.CreateSubnetDetails(
                compartment_id=COMPARTMENT_ID,
                vcn_id=vcn.id,
                display_name="retry-subnet",
                cidr_block="10.0.0.0/24",
                prohibit_public_ip_on_vnic=False,
            )
        ).data
        print("Created subnet (retry-subnet)")

    # Open ports on the security list(s) actually attached to the subnet.
    for sl_id in subnet.security_list_ids or [vcn.default_security_list_id]:
        sl = network.get_security_list(sl_id, retry_strategy=retry).data
        ingress = list(sl.ingress_security_rules or [])
        egress = list(sl.egress_security_rules or [])
        open_already = set()
        for rule in ingress:
            if rule.source != "0.0.0.0/0":
                continue
            if rule.protocol == "all":
                open_already.update(OPEN_PORTS)
            elif rule.protocol == "6":
                tcp = rule.tcp_options
                if tcp is None or tcp.destination_port_range is None:
                    open_already.update(OPEN_PORTS)
                else:
                    open_already.update(
                        range(
                            tcp.destination_port_range.min,
                            tcp.destination_port_range.max + 1,
                        )
                    )
        missing = [port for port in OPEN_PORTS if port not in open_already]
        changed = False
        for port in missing:
            ingress.append(
                oci.core.models.IngressSecurityRule(
                    protocol="6",
                    source="0.0.0.0/0",
                    tcp_options=oci.core.models.TcpOptions(
                        destination_port_range=oci.core.models.PortRange(
                            min=port, max=port
                        )
                    ),
                )
            )
            changed = True
        if not egress:
            egress.append(
                oci.core.models.EgressSecurityRule(
                    protocol="all", destination="0.0.0.0/0"
                )
            )
            changed = True
        if changed:
            network.update_security_list(
                sl.id,
                oci.core.models.UpdateSecurityListDetails(
                    ingress_security_rules=ingress,
                    egress_security_rules=egress,
                ),
            )
            print(f"Updated security list (opened {missing}, egress ok)")

    return subnet.id


COMPUTE = oci.core.ComputeClient(config)


def try_create_instance(subnet_id, ad_name, image_id):
    # Explicit no-retry: one attempt must be exactly one API request,
    # never amplified by SDK-internal retries.
    return COMPUTE.launch_instance(
        oci.core.models.LaunchInstanceDetails(
            compartment_id=COMPARTMENT_ID,
            display_name=INSTANCE_NAME,
            availability_domain=ad_name,
            shape="VM.Standard.A1.Flex",
            shape_config=oci.core.models.LaunchInstanceShapeConfigDetails(
                ocpus=ARM_OCPUS, memory_in_gbs=ARM_MEMORY_IN_GBS
            ),
            source_details=oci.core.models.InstanceSourceViaImageDetails(
                image_id=image_id,
                boot_volume_size_in_gbs=BOOT_VOLUME_SIZE_IN_GBS,
                boot_volume_vpus_per_gb=BOOT_VOLUME_VPUS_PER_GB,
            ),
            create_vnic_details=oci.core.models.CreateVnicDetails(
                subnet_id=subnet_id, assign_public_ip=True
            ),
            metadata={"ssh_authorized_keys": SSH_PUBLIC_KEY},
        ),
        retry_strategy=oci.retry.NoneRetryStrategy(),
    ).data


def sleep_with_jitter(base):
    wait = base + random.randint(0, 15)
    print(f"Waiting {wait}s...")
    time.sleep(wait)


def main():
    print("Checking for existing A1 instances...")
    check_no_existing_a1()

    ad_names = get_availability_domains()
    print(f"Availability domains: {ad_names}")
    check_volume_budget(ad_names)

    subnet_id = ensure_network()
    image_id = get_ubuntu_arm_image()
    print(f"Ubuntu {UBUNTU_VERSION} ARM image ready")

    attempt = 0
    interval = RETRY_INTERVAL
    rate_limit_count = 0
    while True:
        attempt += 1
        # Periodic re-checks (cheap, every 50 attempts): catch an A1
        # created some other way, and refresh the image ID.
        if attempt > 1 and attempt % 50 == 0:
            try:
                check_no_existing_a1()
                check_volume_budget(ad_names)
                image_id = get_ubuntu_arm_image()
            except SystemExit:
                raise
            except Exception as e:
                print(
                    f"Periodic re-check failed ({type(e).__name__}); "
                    "continuing with previous values."
                )
        ad_name = ad_names[(attempt - 1) % len(ad_names)]
        now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
        print(f"\n[{now}] Attempt #{attempt} in {ad_name}...", flush=True)
        try:
            instance = try_create_instance(subnet_id, ad_name, image_id)
            print("\nSuccess! Instance created.")
            print(f"Name: {instance.display_name}")
            print(f"State: {instance.lifecycle_state}")
            print("Check the OCI Console for the public IP.")
            publish_attempt(attempt, "success", "success")
            return
        except oci.exceptions.ServiceError as e:
            message = e.message or str(e)
            text = f"{e.code or ''} {message}".lower()
            if "out of host capacity" in text or "out of capacity" in text:
                print("Out of capacity, retrying...")
                publish_attempt(attempt, "out_of_capacity")
                sleep_with_jitter(interval)
            elif e.status == 429 or e.code == "TooManyRequests":
                # Step down, never hammer: 1st 429 -> 90s interval,
                # 2nd -> 180s for the rest of this run; 600s backoff.
                rate_limit_count += 1
                interval = 90 if rate_limit_count == 1 else 180
                backoff = RATE_LIMIT_BACKOFF
                print(
                    f"Rate limited (429) x{rate_limit_count}, "
                    f"backing off {backoff}s, new interval {interval}s..."
                )
                publish_attempt(attempt, "rate_limited_429")
                sleep_with_jitter(backoff)
            elif e.status and e.status >= 500:
                print(
                    f"Transient server error [{e.status} {e.code}]; "
                    "checking whether an instance was created..."
                )
                try:
                    if existing_a1_instances():
                        print("An A1 instance now exists; treating as success.")
                        publish_attempt(attempt, "success_existing", "success")
                        return
                except Exception:
                    pass
                publish_attempt(attempt, "transient_5xx")
                sleep_with_jitter(interval)
            else:
                publish_attempt(attempt, "fatal_error", "failure")
                fatal(
                    f"Stopping on non-capacity API error "
                    f"[{e.status} {e.code}]: {message}"
                )
        except Exception as e:
            print(
                f"Network/other error ({type(e).__name__}); "
                "checking whether an instance was created..."
            )
            try:
                if existing_a1_instances():
                    print("An A1 instance now exists; treating as success.")
                    publish_attempt(attempt, "success_existing", "success")
                    return
            except Exception as check_error:
                print(f"Existing-instance check failed ({type(check_error).__name__}); continuing.")
            publish_attempt(attempt, "network_error")
            sleep_with_jitter(interval)


if __name__ == "__main__":
    main()
