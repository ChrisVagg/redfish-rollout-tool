"""Constants of the Redfish poller: what to crawl, how to read it, and table styling."""
import hashlib
import os
import re
from pathlib import Path

import requests

ROOT = "/redfish/v1"
# Value of every key ending in @odata.id, @odata.nextLink (paged collections) or @Redfish.ActionInfo.
LINKS = re.compile(r'"[^"]*@(?:odata\.id|odata\.nextLink|Redfish\.ActionInfo)": "([^"]+)"')
TYPE = re.compile(r"#?([^.]*)(?:\.(v\d+_\d+_\d+))?")  # '#Chassis.v1_14_0.Chassis' -> Chassis, v1_14_0
# Not discovered: log services and entries, sessions, accounts, certificates, schema files, registries,
# event subscriptions, and per-core/per-thread sub-processors (the CPU has TotalCores and TotalThreads). They are
# large, secret or not equipment. Any case: iDRAC 8 serves its 238 schema files under /JSONSchemas. The logs are read
# apart, only what is new each --log-interval, by the exporter (LOG_OWNERS)
SKIP = re.compile(r"/(LogServices|Entries|Sessions|Accounts|Roles|Certificates|CertificateLocations|JsonSchemas|"
                  r"Schemas|Registries|Subscriptions|SubProcessors)(/|$)", re.IGNORECASE)
# The BMC's logs, to Loki: the LogServices of its systems, managers and chassis, and its JobService's Log, but not
# OpenBMC's Journal, the BMC's own systemd journal (hundreds of lines a minute), not its events
LOG_OWNERS = ("Systems", "Managers", "Chassis")  # the service root's collections whose members have LogServices
LOG_SKIP = {"Journal"}
LOG_HISTORY = 29 * 86400  # a log's first read sends its last 29 days: Loki takes 30 (loki.yaml), then deletes them
LOG_BUDGET = 120  # seconds a pass over one BMC's logs may take; the rest waits for the next pass
LOG_LATE = 3300  # an entry this much older than its log's newest sent: Loki would refuse it (1h), so it gets the read time
LOG_SKEW = 300  # a BMC clock (LogService DateTime) off ours by this much or more: its entries' times are corrected
# Composition templates (AMI: /Systems/Capabilities) and pending-settings copies (AMI: /Systems/Self/SD) are typed
# like the real resource but are not its current state; links inside these annotations are not followed.
TEMPLATES = ("@Redfish.CollectionCapabilities", "@Redfish.Settings")
OEM = re.compile(r"(^|/)Oem/")
ACTIONS = re.compile(r"(^|/)Actions/")  # operations (standard or Oem), not properties
ACTION = re.compile(r"^(?:.*/)?Actions/(?:[^#]*/)?(#[^/]+)/(.+)$")  # an action's name, and one of its properties
ALLOWED = re.compile(r"^(\w+)@Redfish\.AllowableValues/\d+$")  # one allowed value of an action parameter
OEM_PATH = re.compile(r"(?:(.*)/)?Oem/([^/]+)/?(.*)")  # before Oem, vendor, vendor property
# The oem view: each model's vendor extensions, those that matter to a firmware update first. Why one matters is read
# from its name and path only (ponytail: a name heuristic, it can miss or over-flag; the vendor's schema would say)
OEM_ROW = ("Update", "Extension", "On", "Property", "Value e.g.", "Hosts")
UPDATE_HINTS = tuple((why, re.compile(p, re.IGNORECASE)) for why, p in (
    ("job", r"job|task"), ("bank", r"bank|backup|golden|dual"), ("staging", r"stag|activat|pending|schedul"),
    ("update", r"updat|install|firmware|flash|upgrad")))
WILDCARD = re.compile(r"\\\{(\w+)\\\}")  # {Name} in a re.escape'd MetricProperties URI
# The reason inside a requests error message, without host, URL or object reprs.
REASON = re.compile(r"\[Errno -?\d+\] [^'\"()]+|(?:Read )?timed out|certificate verify failed[^'\"(]*"
                    r"|\d{3} \w+ Error: .*?(?= for url)|too many \d+ error responses")
SCHEMAS = Path(__file__).with_name("schemas")  # DMTF JSON Schemas, fetched once, then read offline
# The site: the folder of one fleet, prod (the default) or lab with SITE=lab. It holds the site's policy and what the
# tools write about it; its hosts are NetBox's site of the same name
SITE = Path(__file__).parent / os.environ.get("SITE", "prod")
# NetBox, the inventory's only source: each service reads it with its own read-only API token, NETBOX_TOKEN
NETBOX_URL = os.environ.get("NETBOX_URL", "http://127.0.0.1:8000")
# What a device's config context may set: how its BMC is reached. Whether it is canary or writable comes from its tags
CONNECTION = ("scheme", "verify", "timeout", "retries", "max_failures", "deadline", "username_env", "password_env")
# A BMC account as a config context may name it: the env vars X_USERNAME and X_PASSWORD, one X. So an edit in NetBox
# can't make a tool send another of its secrets (STATE_DB, NETBOX_TOKEN...) to a BMC as a login
ACCOUNT = re.compile(r"([A-Z][A-Z0-9_]*)_USERNAME \1_PASSWORD")
# The site's firmware catalog: the control plane's, YAML reviewed in git, a folder per site
CATALOG = Path(__file__).parent / "control" / "catalog" / SITE.name
BASELINE = CATALOG / "baseline.yaml"  # the approved firmware version per model and component
IMAGES = CATALOG / "images.yaml"  # the firmware image files kept per model, component and version
# The site's HTTPS image cache, which serves images.yaml's files under the same paths: the agent fetches each image it
# needs into SPOOL, checks its sha256, and pushes it from there. Without one, the files are next to images.yaml
IMAGE_CACHE = os.environ.get("IMAGE_CACHE")
SPOOL = Path(os.environ.get("SPOOL") or SITE / "spool")  # a worker may keep its own, SPOOL
CACHE_CA = SITE / "cache" / "tls.crt"  # the cache's certificate when it is self-signed, as the lab's
ROLLOUT = SITE / "policy.yaml"  # how firmware rolls out on the site: canary, waves, gates
# The rollout policy when the site has none, each value overridable in <site>/policy.yaml or by an option:
#   canary_per_model  hosts of each hardware model that go first (hosts tagged canary in NetBox first)
#   waves             after the canary: the cumulative % of the other hosts done after each wave; it ends with 100
#   max_per_rack      hosts of one rack in the same wave, at most (0: no limit); the rest wait for a later wave
#   strict_waves      the first waves after the canary that, like it, halt on any failure
#   failure_rate      later waves: halt when more than this share of the wave's hosts tried failed
#   max_parallel      updates running at once in a wave (0: the whole wave)
#   soak              seconds to wait after a wave, then re-check its hosts, before the next one (0: none)
ROLLOUT_DEFAULTS = {"canary_per_model": 1, "waves": [5, 25, 100], "max_per_rack": 1, "strict_waves": 1,
                    "failure_rate": 0.02, "max_parallel": 50, "soak": 1800, "drain": None, "undrain": None}
SCHEDULER_TIMEOUT = 24 * 3600  # seconds a drain may take to empty a host, or an undrain to finish, before it fails
TASK_TIMEOUT = 1800  # seconds an update task may run
RETRY_AFTER = 30  # seconds before Loki or the state database is tried again after a failure
REPO = Path(__file__).resolve().parent  # the repository: the worker runs in it, and a plan names its files relative to it
# How a Temporal client connects, its address, namespace and TLS per profile: worker.py's connect, TEMPORAL_CONFIG_FILE
# unless given
TEMPORAL_CONFIG = REPO / "control" / "temporal" / "temporal.toml"
# The task queues, one per worker (worker.py): only a site's rollout worker reaches its BMCs to write, its collect
# worker to read; the ingest is the control plane's
QUEUE, READ_QUEUE, INGEST_QUEUE = f"site-{SITE.name}", f"site-{SITE.name}-read", "ingest"
# The build: the code a worker runs, its Python (not the commands', temporal_client_cli.py) and the pinned packages, as
# sha256. Each worker is a Worker Deployment Version under this build ID (worker.py); make site-up gives it to the
# workers too, so a change of the code recreates them. Not the SDK's default build ID: it hashes each module's top-level
# bytecode only, which an edit inside a function leaves as it was
BUILD = hashlib.sha256(b"".join(f.name.encode() + f.read_bytes() for f in sorted(REPO.glob("*.py")) + [
    REPO / "requirements.txt"] if f.name != "temporal_client_cli.py")).hexdigest()[:12]
SNAPSHOTS = SITE / "snapshots"  # the latest crawl of each host, read by the views
PREVIOUS = SNAPSHOTS / "previous"  # the crawl before it, for the diff view
DMTF = "https://redfish.dmtf.org/schemas/v1/"
KIND = {"Cel": "Temperature", "W": "Power", "kW": "Power", "V": "Voltage", "A": "Current", "RPM": "Rotation speed",
        "{rev}/min": "Rotation speed", "kW.h": "Energy", "J": "Energy", "L/min": "Liquid flow", "L/s": "Liquid flow",
        "Pa": "Pressure", "kPa": "Pressure", "Hz": "Frequency", "%": "Percent", "Percent": "Percent"}
# Limits by property names
LIMIT = re.compile(r"Threshold|Range|Capacity|Limit|Allocated|Requested|Available|Rated|TDP|SetPoint|Throttling")
CRITICAL = "UpperThresholdCritical|Thresholds/UpperCritical/Reading"
# A threshold, in Thermal and Power (UpperThresholdNonCritical) or in a Sensor (Thresholds/UpperCaution/Reading)
THRESHOLD = re.compile(r"(?:(Upper|Lower)Threshold(NonCritical|Critical|Fatal)|Thresholds/(Upper|Lower)(Caution|Critical|Fatal)"
                       r"/Reading)$")
# Firmware of parts, one column per part model
FW_PARTS = (("Drive", "Drive", "Model", r"Revision"),
            ("Controller", "StorageController", "Model", r"FirmwareVersion"),
            ("Controller", "Storage/StorageControllers", "Model", r"FirmwareVersion"),
            ("NIC", "NetworkAdapter", "Model|Id", r"Controllers/\d+/FirmwarePackageVersion"),
            ("PSU", "PowerSupply", "Model", r"FirmwareVersion"),
            ("PSU", "Power/PowerSupplies", "Model", r"FirmwareVersion"))
JOB_TYPES = ("Job", "Task")  # JobService jobs and TaskService tasks: updates and other long-running operations
# Changes on every crawl, so not worth reporting in the diff: clocks and timestamps (readings are numbers).
VOLATILE = re.compile(r"(DateTime|Timestamp|Time)$")

SERVICE = ("Vendor", "Product", "RedfishVersion", "UUID")
SYSTEM = ("Manufacturer", "Model", "SKU", "SerialNumber", "PartNumber", "UUID", "BiosVersion", "HostName",
          "SystemType", "PowerState", "BootProgress/LastState", "Status/State", "Status/Health",
          "Status/HealthRollup", "ProcessorSummary/Count", "ProcessorSummary/Model",
          "MemorySummary/TotalSystemMemoryGiB")
MANAGER = ("ManagerType", "Manufacturer", "Model", "FirmwareVersion", "UUID", "DateTime", "Status/State",
           "Status/Health")
CHASSIS = ("ChassisType", "Manufacturer", "Model", "SerialNumber", "PartNumber", "SKU", "AssetTag",
           "PowerState", "Status/State", "Status/Health", "Status/HealthRollup")

PROPS = ("Property", "Value")
READINGS = ("Resource", "Name", "Property", "Role", "Value", "Units", "Critical", "Precision", "Definition", "Health",
            "State", "Source")
FIELDS = ("resource", "name", "property", "role", "value", "unit", "critical", "precision", "definition", "health",
          "state", "source")
DISCRETE = ("Health", "HealthRollup", "State")  # the discrete values of a Redfish Status, shown exactly as reported
STATUS_LEAF = re.compile(r"^(?:(.*)/)?Status/(?:Health|HealthRollup|State)$")  # path of an object that has a Status
# The network's Ports, by their DMTF URIs: a NetworkAdapter's and a Manager's dedicated ones, not USB, PCIe or fabric
# ports; with every EthernetInterface, the host's network. Not NetworkPort, deprecated for Port
NETWORK_PORT = re.compile(r"/(NetworkAdapters/[^/]+/Ports|DedicatedNetworkPorts)/[^/]+$")
# LinkStatus (EthernetInterface, Port) by how far the link got; -1 not reported
LINK = {"NoLink": 0, "LinkDown": 1, "Starting": 2, "Training": 3, "LinkUp": 4}
INVENTORY_ROW = ("Host", "Vendor", "Project", "Manufacturer", "Model", "Serial", "UUID", "CPUs", "Cores", "GPUs",
                 "Memory GiB", "DIMMs", "Drives", "NICs", "PSUs")
TELEMETRY_ROW = ("Host", "Vendor", "Project", "Readings", "Hottest", "°C", "Critical", "Margin", "Power W",
                 "Not OK")
SENSORS = ("Kind", "Resource", "Name", "Property", "Role", "Value", "Units", "Critical", "Margin", "Health", "State",
           "Source")
COMPLIANCE_ROW = ("Host", "Vendor", "Project", "Model", "On baseline", "Needs")
JOBS_ROW = ("Host", "Resource", "Name", "State", "Status", "Message", "Time")
PREFLIGHT_ROW = ("Host", "Project", "Model", "Updateable", "A/B bank", "Rollback", "Running", "Target", "Direction",
                 "Verdict", "Reasons", "Update methods")
PLAN_ROW = ("Wave", "Hosts", "Members")
HOST_ROW = ("Component", "SoftwareId", "Running", "Target", "Direction", "Updateable", "Push", "Pull", "A/B bank",
            "Rollback", "Verdict", "Reasons")
# Job and task states of work still going on: pre-flight skips the host for now. Any other state but Completed
# (Exception, Killed, Cancelled, Interrupted, UserIntervention...) blocks it until a person looks.
RUNNING_STATES = {"New", "Starting", "Running", "Suspended", "Pending", "Stopping", "Service", "Continue", "Validating",
                  "Cancelling"}
DOTTED = re.compile(r"\d+(?:\.\d+)*")  # DotIntegerNotation, 2.86.86.86: also how versions without a scheme compare
ACTIONS_ROW = ("Wave", "Host", "Component", "Change", "Drain", "Update", "Reset", "Rollback")
VERSIONS_ROW = ("", "Version", "Role", "Planned hosts on it", "Package in the catalog")
# The report, for people: what needs a person, each wave's hosts, the hosts left out of the plan, a host's steps
ACTION_ROW = ("Host", "Wave", "Result", "Why", "Next")
WAVE_ROW = ("Wave", "Host", "Result", "Versions", "Took", "Why")
LEFT_OUT_ROW = ("Host", "Verdict", "Running", "Target", "Why")
STEP_ROW = ("Step", "Started (UTC)", "Took", "Result", "Detail")
REPORT_SCHEMA = "rollout-report/2"  # the version of the report's JSON layout, for the services that read it
# What a host that didn't end updated needs next: these make the report's "action needed"
NEXT_STEP = {"failed": "the old firmware still runs: read the task's messages before trying again",
             "rolled_back": "back on the version from before, verified: find out why the new one failed first",
             "needs_attention": "not verified: check the BMC answers and which version it runs, then give it back; "
                                "its lock stays until make unlock",
             "blocked": "pre-flight blocked it: clear the reasons, then plan again",
             "incomplete": "the run stopped during it: check the BMC before anything else; its lock stays until "
                           "make unlock"}
# The reset types that activate new firmware, most preferred first: graceful before forced
RESET_PREFERENCE = {"Manager": ("GracefulRestart", "ForceRestart"),
                    "ComputerSystem": ("GracefulRestart", "ForceRestart", "PowerCycle"),
                    "Chassis": ("PowerCycle", "FullPowerCycle", "ForceRestart")}
# The end states of a host that count against the rollout: halting looks at them after every wave
FAILED_STATES = {"failed", "rolled_back", "needs_attention"}
CAPABILITIES_ROW = ("Model", "Hosts", "Sample", "Redfish", "Types", "Services", "Actions", "SimpleUpdate",
                    "Push update", "Telemetry", "Sensors", "Attestation")
STYLE = {"OK": "green", "Enabled": "green", "Connected": "green", "Warning": "yellow", "Critical": "bold red",
         "Failed": "bold red", "Stopped": "bold red",
         "go": "green", "skip": "yellow", "block": "bold red",  # pre-flight verdicts
         "updated": "green", "rolled_back": "yellow", "needs_attention": "bold red", "failed": "bold red",  # run
         "passed": "green", "done": "green", "Completed": "green", "blocked": "bold red", "running": "yellow",
         "halted": "bold red", "cancelled": "yellow", "incomplete": "yellow", "skipped": "yellow", "untouched": "dim", "Exception": "bold red"}
# What BIOS/BMC firmware reports instead of a real value (compared case-insensitively); skipped in the summary.
PLACEHOLDERS = {"", "-", "n/a", "na", "none", "unknown", "not available", "not specified", "default string",
                "to be filled by o.e.m.", "system manufacturer", "system product name", "no dimm", "nil", "not present"}
SEVERITY = {"Critical": 0, "Warning": 1}
# No answer at all, as opposed to an error answer: connection refused or dropped, TLS failure, timeout, retries used up.
SILENT = (requests.ConnectionError, requests.Timeout, requests.exceptions.RetryError)
# Faults the lab injects into an update (temporal_client_cli.py start --fault [HOST=]KIND), each where a real one
# would show
FAULTS = {"unhealthy": "the new firmware runs, then the post-check fails, as a health regression would",
          "rejected": "the payload is cut to 8 MiB on its way to the BMC, which refuses it",
          "silent-fail": "the BMC gets the running version's package as the target's: it takes it, the version stays",
          "no-return": "a 45 s reset timeout, shorter than the BMC's boot, so it isn't back in time"}
