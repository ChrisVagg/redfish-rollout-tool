# NetBox: the inventory and the firmware catalog

NetBox, in the control plane, is the only inventory for both sites. The collect and the rollout read their site's
devices over its REST API. Baseline, catalog and policy stay YAML in git, where a merged pull request is the approval;
NetBox [shows the catalog](#the-firmware-catalog-in-netbox) and decides nothing.

| The tools read | From NetBox |
|---|---|
| the BMC's address | the device's out-of-band IP, on its management-only interface `bmc` |
| vendor, model, project, rack | manufacturer, device type, tenant, rack |
| canary, writable | tags; only a tag makes a host writable |
| how its BMC is reached | the merged site and platform config contexts: TLS verify, retries, deadline, and the names of the env vars holding its account |
| a GPU's PCIe Bus-Id | the device's local config context `bus_ids`, `{SerialNumber: Bus-Id}` from the host's `nvidia-smi --query-gpu=serial,pci.bus_id --format=csv`: the label `bus_id` beside `serial_number`, where the BMC doesn't report the bus |

A device is skipped when it has no out-of-band IP, isn't reached over HTTPS, or its account isn't named
`X_USERNAME`/`X_PASSWORD` with both set: an edit in NetBox can't make a tool send another of its secrets (`STATE_DB`,
`NETBOX_TOKEN`…) as a BMC login, or send one in clear. Each service has its own NetBox account and read-only token that
may only view devices; a write gets 403. Who may edit devices in NetBox still decides where a BMC account is sent.

<details>
<summary>The lab in NetBox (7 screenshots)</summary>

![NetBox: the ten lab servers, each with its rack, model and out-of-band IP](netbox/devices.png)
![NetBox: bmc1, its out-of-band IP 127.1.0.1 and its device type GB200 NVL](netbox/device.png)
![NetBox: bmc1's management-only interface bmc with 127.1.0.1/32](netbox/interfaces.png)
![NetBox: the ten BMC addresses, 127.1.0.1 to 127.1.0.10](netbox/ip-addresses.png)
![NetBox: the config context site lab: verify false, retries 1, deadline 300, LAB_USERNAME and LAB_PASSWORD](netbox/config-context.png)
![NetBox: the permissions, each service's account may only view DCIM devices](netbox/permission.png)
![NetBox: the API tokens, one read-only token per service](netbox/tokens.png)

</details>

## Adding a production host

A host is added in NetBox: a device of site `prod` (manufacturer, tenant, rack), a management-only interface `bmc`
with the BMC's address as the out-of-band IP, and a platform (`DELL BMC`, `HPE BMC`…) whose config context names the
account's env vars, which `prod/.env` (git-ignored) sets:

```json
{"username_env": "DELL_REDFISH_USERNAME", "password_env": "DELL_REDFISH_PASSWORD"}
```

## The firmware catalog in NetBox

Git stays the authority, and the rollout reads the files. NetBox holds a read-only copy so an operator sees, on a device's
**Custom Objects** tab, which images and approved versions apply to it. No tool gets a token that writes to NetBox: all of
it runs inside NetBox, with the [Custom Objects](https://github.com/netboxlabs/netbox-custom-objects) plugin.

```
commit → data source clones this repository's git, every minute → event rule on that job → firmware_catalog.py
         (only what is committed, only control/catalog/)                                    makes the objects equal git
```

One `firmware_image` object per image in `images.yaml` and per approved version in `baseline.yaml`:

| Field | From |
|---|---|
| `site` | the catalog's folder, `control/catalog/<site>/` |
| `catalog_model`, `component`, `version` | the keys in `images.yaml` and `baseline.yaml` |
| `file`, `sha256` | `images.yaml`; empty for an approved version with no image |
| `approved` | whether `baseline.yaml` approves this version |
| `vendor`, `hosts` | NetBox's manufacturer for that model's vendor, and the site's devices of that vendor |
| `image` | the row's name and identity: site, model, component, version |

An edit in NetBox is undone by the next sync. A broken commit, or a field in `images.yaml` the object type lacks, errors the
job and changes nothing. `make catalog-test` checks all of this against NetBox itself, inside a transaction it rolls back.

Two limits of the mapping, both from what NetBox records. Prod's device types are `unspecified`, so each Dell model's rows
list all three Dell hosts; a real device type narrows them with no code change. And NetBox records no firmware per device,
so every component of a model maps to the same hosts.

<details>
<summary>The firmware catalog in NetBox (6 screenshots)</summary>

![NetBox: the lab's two firmware images, each with its file, sha256, approval and the ten hosts it maps to](netbox/firmware-images.png)
![NetBox: the approved image, every field from git and its hosts bmc1 to bmc10](netbox/firmware-image.png)
![NetBox: bmc1's Custom Objects tab, the two images that apply to it](netbox/device-firmware.png)
![NetBox: the data source, this repository's git every minute, only the catalog's three files in](netbox/catalog-source.png)
![NetBox: the data source's sync jobs, one a minute](netbox/catalog-sync-jobs.png)
![NetBox: the script's run after a commit moved the approval: 0 created, 2 updated, 0 deleted](netbox/catalog-sync-result.png)

</details>

[← README](../README.md)
