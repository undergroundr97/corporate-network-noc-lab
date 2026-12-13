# Corporate Network & NOC Lab

A two-site, multi-vendor corporate network built from scratch in EVE-NG, with gateway redundancy, a site-to-site IPsec VPN between FortiGate firewalls, centralized network services on Linux, and a NOC stack (Zabbix + Grafana + Telegram) that detects failures and alerts within 3 minutes.

![Topology](docs/topology.png)

## Results

| What | Measured result |
|---|---|
| HSRP gateway failover (hello/hold 1/3 s) | Standby router took over in **3 s** (default timers: 10 s) |
| Site-to-site VPN | IKE SA and IPsec SA established; HQ ↔ branch traffic encrypted, internet traffic stays local (split tunnel) |
| Monitoring | **8 network devices** polled via SNMP through a Zabbix proxy, including the branch over the VPN |
| Alerting | Device failure → Telegram alert in **≤ 3 min** (BR-SW stopped 10:27, alert 10:29) |
| Resilience of the monitoring | Proxy buffered data while isolated and delivered it once connectivity returned |

## Topology

| Site | Device | Role |
|---|---|---|
| Internet | ISP-R (Cisco vIOS) | Simulated ISP: WAN links to both sites, NAT/PAT to the management network |
| HQ | FGT-HQ (FortiGate-VM 7.6) | Edge firewall, NAT, VPN hub side |
| HQ | HQ-BR1, HQ-BR2 (Cisco vIOS) | Inter-VLAN routing (router-on-a-stick), HSRP, OSPF |
| HQ | DSW1, DSW2 (Cisco vIOS-L2) | Distribution, LACP EtherChannel, VTP, 802.1Q trunks |
| HQ | ASW1 (Cisco vIOS-L2) | Access layer, DHCP snooping |
| HQ | Linux server (Ubuntu 20.04) | Kea DHCP, NTP, Syslog, Zabbix proxy |
| Branch | FGT-BR (FortiGate-VM 7.6) | Edge firewall, NAT, DHCP server, VPN |
| Branch | BR-SW (Cisco vIOS-L2) | Branch access switch |
| Management | Zabbix server 7.0 + Grafana 13 | Outside the lab, on the VMware NAT network |

### Addressing

| Network | Purpose |
|---|---|
| 172.16.20.0/24 | HQ VLAN 20 (HR) |
| 172.16.30.0/24 | HQ VLAN 30 (IT) |
| 172.16.40.0/24 | HQ VLAN 40 (servers + switch management) |
| 172.16.0.0/16 | HQ summary, used in routes and VPN selectors |
| VLAN 999 | Native / blackhole VLAN |
| VLAN 100 | Branch LAN (BR-SW access ports, management SVI `.250`) |
| 192.168.100.0/24 | Branch LAN (kept outside the HQ summary on purpose) |
| 10.0.123.0/29 | HQ transit: FGT-HQ ↔ HQ-BR1/HQ-BR2 |
| 10.0.0.0/30, 10.0.0.4/30 | WAN links: ISP-R ↔ FGT-HQ, ISP-R ↔ FGT-BR |
| 192.168.154.0/24 | Management network (VMware NAT, Zabbix server) |

Scheme: the third octet of each HQ network is the VLAN ID; `.254` is the HSRP virtual gateway, `.252`/`.253` are the routers.

## What was built

**Switching:** VLANs propagated with VTP, 802.1Q trunks with a dedicated native VLAN, STP, LACP EtherChannel between distribution switches, DHCP snooping with trusted uplinks.

**Routing and redundancy:** router-on-a-stick on HQ-BR1/HQ-BR2, HSRPv2 per VLAN with tuned timers (1/3 s) and load sharing (HQ-BR1 active for VLAN 20, HQ-BR2 active for VLANs 30 and 40), OSPF between the routers, static default route to the firewall, HQ summarized as 172.16.0.0/16.

**Firewalls and VPN:** FortiGate policies with NAT for internet access, IKEv2 site-to-site IPsec VPN between FGT-HQ and FGT-BR with route-based tunnel interfaces, phase 2 selectors 172.16.0.0/16 ↔ 192.168.100.0/24, blackhole route for the remote subnet, split tunnel.

**Network services (Linux):** centralized Kea DHCP for the HQ VLANs through `ip helper-address` relay, chrony as the lab's NTP server, rsyslog receiving logs from every device into one file per source IP.

**NOC:**
- Zabbix proxy (active mode, SQLite) on the HQ Linux server, reporting to the Zabbix server.
- 8 hosts added in one step by importing a YAML file ([zabbix/lab-hosts.yaml](zabbix/lab-hosts.yaml)) with `Cisco IOS by SNMP` and `FortiGate by SNMP` templates. SNMP v2c is read-only and restricted by ACL to the proxy.
- Grafana dashboard: active problems, availability per device (UP/DOWN), WAN and VPN tunnel traffic, CPU and memory. Grafana reads Zabbix through a dedicated read-only user.
- Telegram alerts through a Zabbix trigger action (severity ≥ Average, host groups `Lab/HQ` and `Lab/Filial` (branch)), with problem and recovery messages.

![NOC dashboard during a failure](docs/screenshots/grafana-noc-down.png)

![Telegram alert for BR-SW](docs/screenshots/telegram-alert.png)

## Troubleshooting log

Real problems found while building the lab, and how each was solved.

| Problem | Root cause | Fix |
|---|---|---|
| FortiGate VPN Wizard fails: "Maximum number of entries has been reached" | The wizard creates extra objects that exceed the evaluation license limits | Built phase 1, phase 2, routes and policies individually via CLI |
| HQ hosts reached the firewall but not the internet | HQ routers had no default route | Static default route on HQ-BR1/HQ-BR2 to FGT-HQ |
| Branch switch management unreachable | Management IP on VLAN 1 while the ports were access VLAN 100 | Moved the SVI to VLAN 100 |
| BR-SW still unreachable from HQ | vIOS-L2 has `ip routing` enabled, so `ip default-gateway` is ignored | Static default route `ip route 0.0.0.0 0.0.0.0 192.168.100.1` |
| Zabbix proxy service would not start | Config file not readable by the `zabbix` user after editing | Restored ownership/permissions (`root:zabbix`, 640) |
| Proxy could not reach the Zabbix server | ISP-R does not NAT lab → management traffic, and the server had no return route | Static route to 10.0.0.0/24 via ISP-R on the server |
| FGT-BR did not answer SNMP over the VPN | SNMP administrative access disabled on the interface that owns the queried IP | Enabled SNMP access on port2 |
| No Telegram alerts for the new devices | Trigger action still filtered by an old host group | Conditions changed to the `Lab/HQ` and `Lab/Filial` (branch) host groups |
| First failure test alerted for every device at once | The switch that was stopped also carried the proxy's uplink, isolating the monitoring | Re-tested with a device outside the proxy path; documented the dependency |
| Grafana showed a failed device as UNKNOWN | Availability item uses 0 = unavailable, 1 = available, 2 = unknown, and values arrive aggregated | Range-based value mappings |

## Known limitations

- **FortiGate-VM evaluation license:** 1 vCPU / 2 GB, 3 interfaces, 3 firewall policies, 3 routes and low encryption only, so the VPN uses DES/SHA-256. A licensed FortiGate would use AES-256.
- **vIOS-L2 images** do not expose CPU or memory through the Cisco MIBs used by the Zabbix template, so those panels show routers and firewalls only. Interface, traffic and availability data work normally.
- The Linux server is a single point of failure for DHCP, NTP, Syslog and monitoring, and its uplink depends on ASW1.

## Repository layout

```
configs/cisco/       Running configs of the Cisco devices (sanitized)
configs/fortigate/   FortiGate config sections (sanitized)
linux/               Netplan, Kea, chrony, rsyslog and Zabbix proxy configs
zabbix/              Host import file (YAML)
grafana/             Dashboard export (JSON)
docs/                Topology and screenshots
scripts/sanitize.sh  Removes secrets from configs before committing
scripts/collect_configs.py  Collects the configs from the lab (see below)
```

## Automated config collection

[`scripts/collect_configs.py`](scripts/collect_configs.py) rebuilds `configs/`, `linux/` and `grafana/` from the running lab:

1. Reads each node's console address from the EVE-NG API.
2. Connects to the consoles over telnet with Netmiko and runs read-only commands: `show running-config` on Cisco, a fixed set of `show` commands on FortiGate, and the service config files on Linux, without comment lines.
3. Exports the NOC dashboard through the Grafana API.
4. Runs `scripts/sanitize.sh` on the results.

The only change it makes on a device is `set output standard` on the FortiGate console, which turns off paging. Credentials come from environment variables, a git-ignored `scripts/credentials.local` or a hidden prompt. They are never stored in the code or printed.

```
pip install netmiko
python scripts/collect_configs.py --eve <EVE_IP> --list
python scripts/collect_configs.py --eve <EVE_IP> --lab "/<lab>.unl" --list
python scripts/collect_configs.py --eve <EVE_IP> --lab "/<lab>.unl"
```

## Tools and versions

EVE-NG Community 6.2 · Cisco vIOS / vIOS-L2 · FortiGate-VM 7.6.8 · Ubuntu 20.04 · Kea DHCP · chrony · rsyslog · Zabbix 7.0 (server and proxy) · Grafana 13.3 with the Zabbix plugin 6.10

## Security note

All configs in this repository were passed through `scripts/sanitize.sh`. VPN pre-shared keys, SNMP communities, passwords and the Telegram bot token are not included.
