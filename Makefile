# Redfish firmware tooling: `make` lists every target. The parts:
#   poller.py       how the collect reads each BMC's Redfish resources, and the views of what it read
#   rollout.py      plans firmware updates (pre-flight, a canary, then waves) and a host's steps; reports pipelines
#   workflows.py    the Temporal workflows: a pipeline (plan, approval, canary, approval, waves), the collect, the
#                   subscriptions and the ingest
#   activities.py   what the workflows do: Redfish, the state database, the ingest's scripts, through rollout.py and
#                   poller.py
#   worker.py       the workers: a site's rollout and collect workers, the control plane's ingest worker
#   temporal_client_cli.py
#                   the commands make runs: start, approve, cancel, report, plan, unlock, subscribe, ingest
#   control/        the control plane, one per fleet: NetBox, the state database, Temporal, the approved store,
#                   observability
#   site/           a site, one per site: the collect worker, a Prometheus agent, the image cache, the rollout
#                   worker; it connects out only
#   lab/            the lab's hardware: 10 emulated OpenBMC BMCs, QEMU in Docker, the only BMCs the rollout updates
# Every target runs on the lab unless SITE=prod: the real fleet in prod/, read-only.

SITE      ?= lab
PY        := venv/bin/python
# the workers' build, a sha256 of their code (constants.BUILD): given to them, so a change of the code recreates them
BUILD      = $(shell $(PY) -c 'import constants; print(constants.BUILD)')
VIEWS     := health firmware inventory telemetry capabilities diff
WIDTH     := 200
# the ingest worker runs in the repository, at its own path, as the account make runs as with the Docker socket's group
CONTROL   := REPO_DIR=$(CURDIR) INGEST_USER=$$(id -u):$$(stat -c %g /var/run/docker.sock) \
             docker compose -f control/docker-compose.yaml
SITE_STACK = docker compose -p redfish-site-$(SITE) -f site/docker-compose.yaml
LAB       := docker compose -f lab/docker-compose.yaml
# a service's read-only NetBox token, from control/netbox/.tokens.env: $(call token,POLLER) or ROLLOUT
token      = NETBOX_TOKEN=$$(sed -n 's/^NETBOX_TOKEN_$(1)=//p' control/netbox/.tokens.env 2>/dev/null)
# the rollout state database, where a pipeline keeps its plan, locks its hosts and adds its events, as the account
# redfish_rollout_sa
DB         = STATE_DB=postgresql://redfish_rollout_sa:$$(sed -n 's/^REDFISH_ROLLOUT_SA_PASSWORD=//p' control/state/.state.env \
             2>/dev/null)@127.0.0.1:5432/rollout
# Grafana's read-only account on it
STATE_RO   = STATE_GRAFANA_PASSWORD=$$(sed -n 's/^GRAFANA_PASSWORD=//p' control/state/.state.env 2>/dev/null)
# the workers' NetBox tokens: the rollout worker's, the rollout's; the collect worker's, the poller's
ROLLOUT_TOKEN = ROLLOUT_$(call token,ROLLOUT) POLLER_$(call token,POLLER)
# Temporal's CLI, from its admin tools' image, on the control plane's network: its profile control of
# control/temporal/temporal.toml, the file the workers and commands read
TEMPORAL_CLI = $(CONTROL) run --rm --no-deps -T -v $(CURDIR)/control/temporal/temporal.toml:/etc/temporal.toml:ro \
               -e TEMPORAL_CONFIG_FILE=/etc/temporal.toml -e TEMPORAL_PROFILE=control --entrypoint temporal \
               temporal-schema
# the firmware dry-run and update work on
FIRMWARE   = $(or $(COMPONENT),Manager (BMC))

ifeq ($(SITE),lab)
  # OpenBMC's public default account; the rollout worker sends its events to Loki
  ENV       := SITE=lab LAB_USERNAME=root LAB_PASSWORD=0penBmc LOKI=http://127.0.0.1:3100 \
               IMAGE_CACHE=https://127.0.0.1:8443 $(DB)
  # pre-flight can't put OpenBMC versions in order, so the lab allows either direction
  PLAN_ARGS := --allow-downgrade
  # the lab site: its BMCs' metrics on :9101, its Prometheus agent on :9201, its rollout worker's metrics on :9301, and
  # the image cache, as it updates firmware; a collect every 5 min
  SITE_ENV  := METRICS_PORT=9101 AGENT_PORT=9201 WORKER_PORT=9301 COMPOSE_PROFILES=cache,events,rollout \
               EVENT_PORT=8088 COLLECT_INTERVAL=300
else ifeq ($(SITE),prod)
  # the BMC accounts, from prod/.env
  ENV       := set -a; [ ! -f prod/.env ] || . prod/.env; set +a; SITE=prod
  # the production site: its BMCs' metrics on :9102, its Prometheus agent on :9202, its BMCs' logs to Loki; no cache
  # and no rollout worker, as it is only read; a collect every 5 min
  SITE_ENV  := METRICS_PORT=9102 AGENT_PORT=9202 LOKI=http://127.0.0.1:3100 WORKER_PORT=9302 COLLECT_INTERVAL=300
else
  $(error SITE is lab or prod, not "$(SITE)")
endif
LAB_ONLY = $(if $(filter lab,$(SITE)),,$(error make $@ writes to the BMCs, so it runs on the lab only: prod is read-only))

define HELP
Usage: make <target> [SITE=prod] [HOST=...] [COMPONENT="..."] [ARGS="..."]
Every target runs on the lab unless SITE=prod: the real fleet in prod/, which is only ever read.

Setup
  make setup               create venv/ and install requirements.txt
  make test                the rollout's decisions on recorded Redfish data, in seconds, no BMC needed; the
                           pipeline's workflow in Temporal's test server (downloaded once, about 30 MB); the
                           workflows replayed against lab histories (tests/histories); the state database's tests
                           need it, else they're skipped
  make histories           record those histories: of each workflow, the lab's richest recent run this checkout
                           replays, its actors and host made generic. After a change make test can't replay, once no
                           older run is open
  make mutations           break each safety rule of the tools, in a copy: each break must fail a test
  make catalog-test        the firmware catalog's sync in NetBox itself, from a throwaway git repository; everything it
                           does is rolled back. Needs make control-up

Control plane: one per fleet, every port on 127.0.0.1; the sites connect to it, never it to them
  make control-up          start NetBox (http://127.0.0.1:8000, admin's password: control/netbox/.netbox.env), the state
                           database (127.0.0.1:5432; its passwords: control/state/.state.env), Temporal
                           (127.0.0.1:7233, its UI http://127.0.0.1:8233, no write actions), the approved store,
                           Prometheus, Loki and Grafana (http://127.0.0.1:3000, account:
                           control/observability/grafana/.grafana.env). NetBox's worker pulls the committed firmware
                           catalog from git every minute. Give NetBox the services' read-only accounts
                           (tokens: control/netbox/.tokens.env) and, when it has none, the lab's ten BMCs. Its
                           ingest worker runs the firmware's ingest, a Temporal workflow; when the catalog is
                           missing, an ingest of OpenBMC's two newest builds, approved already
  make control-down        stop it; its data stays in volumes
  make ingest              download OpenBMC's two newest builds, check them in a sandbox with no network, then wait
                           for an approval (make approve PIPELINE=ingest) to upload them into the store and write the
                           lab's catalog
  make state               every host's lock, then each host's latest state, then each pipeline's result
  make unlock HOST=...     give back a host's lock once a person checked it, with an event of who; several: HOST="a b".
                           Refused while its pipeline still runs on it, unless it left the host needs_attention

Site: one per site, SITE=lab (the default) or prod; every connection goes out, to the control plane
  make site-up             start its collect worker, the only reader of its BMCs: the site's collect, a Temporal
                           workflow every 5 min, each BMC read whole, its metrics for Prometheus, its snapshot and the
                           views, its new log entries to Loki; and its Prometheus agent, which pushes to the control
                           plane's Prometheus. On the lab also its HTTPS image cache on :8443, its event receiver
                           (Vector) on :8088, which writes the BMCs' events to Loki, and its rollout worker, which runs
                           the lab's pipelines: the only one that updates a BMC. A worker is recreated when its code
                           changed (a new build), once every running workflow replays on it (make replay)
  make replay              replay every running workflow against this checkout: what the workers it starts would
                           do with each at its next step
  make site-logs           follow its workers' and agent's logs
  make site-down           stop it

Lab: 10 emulated OpenBMC BMCs, QEMU in Docker, on 127.1.0.1-10
  make lab-up              start the control plane and the lab site, then boot the BMCs (about 10 min)
  make lab-down            stop them; each keeps its flash
  make lab-reset           stop them and wipe their flash: they boot the older build again; the store keeps its images
  make lab-clean           delete the BMCs' flash and the lab's catalog: lab-up then ingests the newest builds again
  make subscribe           each BMC's EventService posts its events to the lab site's receiver, then Loki: now, then
                           every hour on a Temporal schedule, which keeps what is there; lab-up runs it. ARGS=--remove
                           deletes them and the schedule

Views: what the site's collect read, from <site>/snapshots/; it writes them all into <site>/reports/ too
  make health              health per host, then everything not OK, jobs to check and failed requests
  make firmware            firmware per host and per model, against the baseline
  make inventory           a row per host: identity, CPUs, GPUs, memory, drives, NICs, PSUs
  make telemetry           every sensor with its thresholds; hottest and highest power per host
  make capabilities        what each model can do: Redfish version, services, actions, update methods
  make diff                what changed between the last two collects
  make oem [MODEL=...]     each model's vendor (Oem) extensions per BMC firmware, update-related first; discovery only
  make detail HOST=...     everything about one host

Rollout: firmware updates as a pipeline, a Temporal workflow: plan, approval, canary, approval, waves
  make plan                pre-flight, read-only: per host, what it can update and how (COMPONENT for its waves); a
                           standalone Temporal activity in the site's collect worker, its view in <site>/reports/plan.*
  make dry-run             the plan of COMPONENT and what each host would get; no firmware changes
  make temporal ARGS=...   Temporal's CLI on the pipelines' namespace, rollout: workflow list, activity list...; the
                           collects' and plans' with --namespace collect
  make update              start a pipeline, once make test passes, the lab only: the plan in the lab's worker, then
                           it waits for an approval; it follows the pipeline and shows its report
  make approve             start the stage that waits: the canary, then the waves once the canary passed
  make report              the newest pipeline's report: the verdict, then every host (HOST=... for its steps)
  make watch               follow a running pipeline from a second terminal; or the Temporal UI, step by step
  make cancel              stop the running pipeline: no host starts after it, the hosts under way finish so none is
                           left mid-flash, and the locks go back
  make fault SCENARIO=...  a bad update on the lab: silent-fail, unhealthy, rejected, bad-checksum, no-return, hybrid;
                           success, a good one, the control

COMPONENT is the firmware row to plan or update; dry-run and update take "Manager (BMC)" without it.
PIPELINE=pipeline-... names another pipeline than the newest for approve, report and cancel; ingest, the ingest.
ARGS passes more options to the command, e.g. make health ARGS="--html health.html".
ROLLOUT_ACTOR names who plans, approves or cancels, in the plan, the events and the report; without it, the account
and host make runs as.

First run: make setup lab-up, then make dry-run, make update, make approve twice (the canary, then the waves).
make site-up SITE=prod reads the real fleet into Grafana's Prod folder.
To roll the lab back, swap the commented line in control/catalog/lab/baseline.yaml and run make update again.
endef
export HELP

.DEFAULT_GOAL := help
.DELETE_ON_ERROR:
.PHONY: help setup test mutations catalog-test control-up control-down ingest state unlock site-up site-logs site-down lab-up lab-down \
        lab-reset lab-clean subscribe $(VIEWS) oem detail plan dry-run temporal update approve report watch \
        cancel fault replay histories

help:
	@printf '%s\n' "$$HELP"

setup:
	python3 -m venv venv
	$(PY) -m pip install -r requirements.txt

# the gate: every change, and before any real update
test:
	$(DB) $(PY) tests/test_rollout.py

# the audit, before changing a safety rule: it finds each rule by its line, so it can't be the gate
mutations: control/netbox/.netbox.env control/netbox/.tokens.env control/state/.state.env \
           control/observability/grafana/.grafana.env
	$(CONTROL) up --detach --wait state-postgres
	$(DB) $(PY) tests/mutations.py

# The firmware catalog's sync, in NetBox itself: everything it does is rolled back
catalog-test:
	$(CONTROL) exec -T netbox /opt/netbox/venv/bin/python /opt/netbox/netbox/manage.py shell --no-startup --no-imports \
	  --interface python < tests/test_firmware_catalog.py

# ---- Control plane ----
# Up, then Temporal's namespaces, made once: rollout, the pipelines', a closed workflow's history kept 30 days, as Loki
# keeps events; collect, the collects' and plans', kept 12 h, as their metrics are Prometheus's and their logs Loki's.
# Then the ingest worker, which needs the namespace, and the sandbox's image, which it runs. Then NetBox's seed (the
# services' accounts and tokens, the sites, and the lab's BMCs when it has none), then the ingest into the store when
# the catalog is missing, approved by make itself: download-fw-package.sh downloads, verify-fw-package.sh checks in the
# sandbox, with no network, and lists what passed, promote-store-fw-package.sh uploads what it listed. Every package
# the catalog names must then be in the store: a store that just started answers before its volumes are registered, so
# each read is retried for 30 s
control-up: control/netbox/.netbox.env control/netbox/.tokens.env control/state/.state.env \
            control/temporal/.temporal.env control/observability/grafana/.grafana.env
	chmod 600 control/observability/grafana/.grafana.env  # its admin password: yours only, as make's secrets are
	python3 control/observability/grafana/prod_dashboards.py
	$(STATE_RO) $(CONTROL) up --detach --wait --remove-orphans
	@$(TEMPORAL_CLI) operator namespace describe --namespace rollout > /dev/null 2>&1 || \
	  $(TEMPORAL_CLI) operator namespace create --namespace rollout --retention 30d
	@$(TEMPORAL_CLI) operator namespace describe --namespace collect > /dev/null 2>&1 || \
	  $(TEMPORAL_CLI) operator namespace create --namespace collect --retention 12h
	$(CONTROL) build sandbox
	$(PY) temporal_client_cli.py replay
	BUILD=$(BUILD) $(CONTROL) --profile ingest up --detach --wait --build ingest-worker
	$(CONTROL) exec -T netbox /opt/netbox/venv/bin/python /opt/netbox/netbox/manage.py shell --no-startup --no-imports \
	  --interface python < control/netbox/seed.py
	[ -f control/catalog/lab/images.yaml ] && [ -f control/catalog/lab/baseline.yaml ] && [ -f lab/bmc.mtd ] || \
	  $(TEMPORAL_CLI) workflow execute --type Ingest --task-queue ingest --workflow-id ingest \
	    --input '{"approved_by": "make control-up"}'
	@for f in $$(sed -n 's/.*{file: "\([^"]*\)".*/\1/p' control/catalog/lab/images.yaml); do \
	  ok=; for i in 1 2 3 4 5 6 7 8 9 10; do \
	    $(CONTROL) exec -T store wget -q --spider "http://127.0.0.1:8888/buckets/firmware/$$f" && { ok=1; break; }; sleep 3; \
	  done; \
	  [ -n "$$ok" ] || { echo "The store lost $$f, its volume deleted: make lab-clean lab-up ingests the newest builds again"; exit 1; }; \
	done

control-down:
	$(CONTROL) --profile ingest down

state:
	@$(CONTROL) exec -T state-postgres psql -U rollout -d rollout -c 'SELECT * FROM host_locks ORDER BY host' \
	  -c "SELECT DISTINCT ON (host) host, pipeline, stage, wave, step, state, at, left(detail, 80) AS detail \
	      FROM host_state ORDER BY host, at DESC" \
	  -c 'SELECT pipeline, result, started, ended FROM pipeline_results ORDER BY pipeline DESC LIMIT 10'

# A person checked the host: its lock goes, whichever pipeline held it, and an event says who gave it back; not while
# that pipeline still runs on it. A standalone activity on the site's rollout worker
unlock:
	$(if $(HOST),,$(error set HOST, e.g. make unlock HOST=127.1.0.1))
	$(ENV) $(PY) temporal_client_cli.py unlock $(HOST)

# The firmware's ingest, in the control plane's ingest worker: it waits for make approve PIPELINE=ingest before the
# upload; ARGS=--approve approves it now
ingest:
	$(PY) temporal_client_cli.py ingest $(ARGS)

# ---- Site ----
# The site's collect worker and agent, and on the lab the image cache, the event receiver and the rollout worker;
# SITE_ENV sets each site's ports
site-up: $(if $(filter lab,$(SITE)),lab/cache/tls.crt site/.events.env)
	$(ENV) $(PY) temporal_client_cli.py replay
	$(ENV) $(DB) $(SITE_ENV) BUILD=$(BUILD) $(ROLLOUT_TOKEN) $(SITE_STACK) up --detach --build --wait --remove-orphans

# Every running workflow replayed against this checkout's workflows.py, as the workers it starts would continue each:
# site-up and control-up run it first, so a change a running pipeline can't replay recreates no worker
replay:
	$(ENV) $(PY) temporal_client_cli.py replay

# The histories make test replays: of each workflow, the lab's richest recent run this checkout replays, into
# tests/histories/
histories:
	$(PY) temporal_client_cli.py histories

site-logs:
	$(ENV) $(SITE_ENV) $(ROLLOUT_TOKEN) $(SITE_STACK) logs --follow collect-worker prometheus-site-agent \
	  $(if $(filter lab,$(SITE)),rollout-worker)

site-down:
	$(ENV) $(SITE_ENV) $(ROLLOUT_TOKEN) $(SITE_STACK) down

# ---- Lab ----
# The BMCs boot from the older build's bmc.mtd, which the control plane's ingest writes
lab-up: lab/qemu-system-arm control-up site-up
	$(LAB) up --detach --build --wait
	$(MAKE) subscribe

lab-down:
	$(LAB) down

# The BMCs' flash volumes only: the store keeps its images, as a fleet reset never touches the approved store
lab-reset:
	$(LAB) down
	docker volume ls -q --filter name=redfish-lab_bmc | xargs -r docker volume rm

lab-clean:
	$(LAB) down --volumes
	rm -rf control/catalog/lab lab/bmc.mtd lab/spool control/ingest/staging

# OpenBMC's prebuilt QEMU, which emulates the GB200 NVL's BMC (an AST2600)
lab/qemu-system-arm:
	curl -sfL -o $@ https://jenkins.openbmc.org/job/latest-qemu-x86/lastSuccessfulBuild/artifact/qemu/build/qemu-system-arm
	chmod +x $@

# The image cache's self-signed certificate, for 127.0.0.1; rollout.py trusts it from lab/cache/tls.crt
lab/cache/tls.crt:
	openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -subj /CN=127.0.0.1 -addext subjectAltName=IP:127.0.0.1 \
	  -keyout lab/cache/tls.key -out $@ 2>/dev/null

# ---- Poller ----
$(VIEWS):
	$(ENV) $(PY) poller.py $@ $(ARGS)

oem:
	$(ENV) $(PY) poller.py oem $(if $(MODEL),--model "$(MODEL)") $(ARGS)

detail:
	$(if $(HOST),,$(error set HOST, e.g. make detail HOST=127.1.0.1))
	$(ENV) $(PY) poller.py detail $(HOST) $(ARGS)

# ---- Rollout ----
# The plan and the dry run: a standalone Temporal activity in the site's collect worker (make site-up), read-only
plan:
	$(ENV) $(PY) temporal_client_cli.py plan $(if $(COMPONENT),"$(COMPONENT)") $(PLAN_ARGS) $(if $(HOST),--hosts $(HOST)) $(ARGS)

dry-run:
	$(ENV) $(PY) temporal_client_cli.py plan "$(FIRMWARE)" $(PLAN_ARGS) $(ARGS)

# The pipeline runs in the lab's rollout worker (make site-up), which reads the plan's files from this repository
update: test
	$(LAB_ONLY)
	$(ENV) $(PY) temporal_client_cli.py start "$(FIRMWARE)" $(PLAN_ARGS) $(ARGS)

approve:
	$(LAB_ONLY)
	$(ENV) $(PY) temporal_client_cli.py approve $(if $(PIPELINE),--pipeline $(PIPELINE)) $(ARGS)

report:
	$(ENV) $(DB) $(PY) temporal_client_cli.py report $(if $(PIPELINE),--pipeline $(PIPELINE)) $(if $(HOST),--host $(HOST)) $(ARGS)

watch:
	$(ENV) $(DB) watch -c -n 5 "COLUMNS=$(WIDTH) FORCE_COLOR=1 $(PY) temporal_client_cli.py report"

# Temporal's CLI on the rollout namespace, e.g. make temporal ARGS="activity list", or a plan as a standalone activity:
# make temporal ARGS='activity execute --namespace collect --type plan_view --task-queue site-lab-read --activity-id
#   plan-1 --start-to-close-timeout 30m --input "{\"component\": \"Manager (BMC)\"}"'
temporal:
	@$(TEMPORAL_CLI) $(ARGS)

# A person stops a pipeline: an Update to its workflow, with who, which it checks before each host and during a soak;
# refused when it was cancelled already or has ended. The hosts under way finish first: never stopped mid-flash
cancel:
	$(ENV) $(PY) temporal_client_cli.py cancel $(if $(PIPELINE),--pipeline $(PIPELINE))

# Each lab BMC's EventService to the lab site's event receiver, at the address the BMCs reach the host on: their
# network's gateway. In the rollout worker, which has the receiver's credentials: now, then every hour
subscribe:
	$(LAB_ONLY)
	$(ENV) $(PY) temporal_client_cli.py subscribe \
	  --receiver http://$$(docker network inspect redfish-lab_default -f '{{(index .IPAM.Config 0).Gateway}}'):8088 $(ARGS)

fault:
	$(LAB_ONLY)
	$(if $(SCENARIO),,$(error set SCENARIO: silent-fail, unhealthy, rejected, bad-checksum, no-return, hybrid or success))
	$(ENV) ./lab/scenario.sh "$(SCENARIO)" $(PLAN_ARGS) $(ARGS)

# ---- The control plane's secrets ----
# Grafana's admin account is yours to choose: make doesn't make it
control/observability/grafana/.grafana.env:
	@echo "First create $@ with GRAFANA_ADMIN_USERNAME=... and GRAFANA_ADMIN_PASSWORD=...: Grafana's admin" \
	  "account (README, The lab)"; exit 1

# NetBox's secrets, random and made once: never shown, read from the file
control/netbox/.netbox.env:
	@umask 077; python3 -c 'import secrets, string; \
	r = lambda n: "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(n)); db = r(32); \
	print(f"SECRET_KEY={r(60)}\nAPI_TOKEN_PEPPER_1={r(60)}\nDB_PASSWORD={db}\nPOSTGRES_PASSWORD={db}\n" \
	      f"REDIS_PASSWORD={r(32)}\nSUPERUSER_PASSWORD={r(24)}")' > $@
	@echo "Made $@: NetBox's secrets and the admin's password"

# The services' read-only NetBox tokens, random and made once: never shown, read from the file. seed.py gives each to
# its account
control/netbox/.tokens.env:
	@umask 077; python3 -c 'import secrets, string; \
	r = lambda n: "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(n)); \
	print("".join(f"NETBOX_TOKEN_{s}=nbt_{r(12)}.{r(40)}\n" for s in ("POLLER", "ROLLOUT")), end="")' > $@
	@echo "Made $@: the services' read-only NetBox tokens"

# Its passwords, random and made once: never shown, read from the file. The owner's, the rollout's (redfish_rollout_sa)
# and Grafana's
# The lab site's event receiver's credentials, which each BMC's subscription carries
site/.events.env:
	@umask 077; python3 -c 'import secrets; print(f"EVENT_USERNAME=bmc-events\nEVENT_PASSWORD={secrets.token_urlsafe(24)}")' > $@
	@echo "Made $@: the event receiver's credentials"

# Temporal's own database password, random and made once: never shown, read from the file. Under the three names the
# database, the server and its schema tool read
control/temporal/.temporal.env:
	@umask 077; python3 -c 'import secrets; p = secrets.token_urlsafe(24); \
	print(f"POSTGRES_PASSWORD={p}\nPOSTGRES_PWD={p}\nSQL_PASSWORD={p}")' > $@
	@echo "Made $@: Temporal's database password"

control/state/.state.env:
	@umask 077; python3 -c 'import secrets; \
	print("".join(f"{k}_PASSWORD={secrets.token_urlsafe(24)}\n" \
	              for k in ("POSTGRES", "REDFISH_ROLLOUT_SA", "GRAFANA")), end="")' > $@
	@echo "Made $@: the state database's passwords"
