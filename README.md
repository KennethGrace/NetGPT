# NetGPT: The Network Engineering GPT

[![License](https://img.shields.io/badge/License-MIT-yellow?style=flat-square)](https://mit-license.org)
[![Author](https://img.shields.io/badge/Author-Kenneth_J_Grace-orange?style=flat-square)](https://kennethjeffersongrace.com)

NetGPT gives language models read-only access to network devices. It is an [MCP](https://modelcontextprotocol.io) server: any MCP client, such as Claude Code or Claude Desktop, can be the chat interface, and the client runs the tool-calling loop. `netgpt-chat` does the same with a local model served by [Ollama](https://ollama.com), so device output never leaves the machine.

The tools return typed records grouped by network layer (LLDP adjacencies, MAC tables, ARP bindings, routes, reachability). That makes them useful to a model and also to anything else that wants to draw the network.

## Tools

| Tool             | What it returns                                                                         |
|------------------|-----------------------------------------------------------------------------------------|
| `list_devices`   | The devices in the inventory, with platform, address, and role, and what each says about itself: its hostname, hardware model, operating system and version, serial number, when it last started, and how long it has been up. While NetGPT polls, it opens with what is going on in the network. |
| `show`           | The text output of one read-only CLI command on one device.                             |
| `lldp_neighbors` | LLDP adjacencies across many devices.                                                   |
| `interfaces`     | Each logical interface's network instance, whether it routes or bridges, its addresses, and its state. |
| `mac_table`      | Layer 2 forwarding entries across many devices, or those for a MAC, a VLAN, or a port.  |
| `arp_table`      | ARP bindings across many devices, or those for an address, a network, a MAC, or a port. |
| `routes`         | The routing table of a network instance (VRF) across many devices: IPv4, and IPv6 where the platform reads it. Or each device's route for a destination, and the routes inside it. |
| `bgp_sessions`   | Each device's BGP sessions: the peer and local addresses and AS numbers, the peer's router ID, the session's description, the state, the last error, the address families, and the prefixes received. |
| `ospf_neighbors` | Each device's OSPF neighbors: the interface and area, the neighbor's router ID and address, and the adjacency's state. |
| `ospf_interfaces`| The interfaces each device runs OSPF on: area and its type, network type, cost, passive or not, authentication, hello and dead intervals, MTU, and the DR and BDR. For each network two routers share, the settings their ends disagree on, and how the other interfaces are set. |
| `topology`       | The network as one graph at layer 2, at layer 3, or as OSPF sees it, merged from every device's tables, with the evidence for each link. Or the part of it around a device, a host, a MAC, a network, or a link. |
| `forwarding_path`| The path packets take from a source to a destination, hop by hop, read from each device's routing table. |
| `ping`           | Replies to ICMP echo requests sent from a device, inside one of its network instances.  |
| `ping_sweep`     | The addresses that answer ICMP in a network, pinged from a device (inside one of its network instances) or from the NetGPT host itself. |
| `interface_traffic` | Each port's traffic in and out (Mbit/s, and percent of its speed), its average and busiest interval over the window, the errors, discards, and link flaps counted, and which output queues dropped packets for lack of room, from counters NetGPT polls. |
| `changes`        | What changed in the devices' tables over a window, from the history NetGPT keeps: each LLDP neighbor, interface, route, BGP session, OSPF neighbor, and OSPF interface that came, went, or changed, and each device that restarted or changed its software, and when, with any time a device couldn't be read. |

The multi-device tools query devices concurrently. A device that fails shows up as an error next to the other devices' results rather than failing the whole call. A device can be named without its domain (`core1` for `core1.example.net`) when only one device's name starts that way.

On a real network one table from every device can be more than a small model can read. Four Nexus switches' MAC tables are 1,348 entries and more than 64K tokens, and qwen3.8 on one 24 GB GPU has 64K of context. So the tables take filters, written as an engineer or a model would write them:

- `mac`: any part of a MAC address, in any spelling (`0200.c0ff.ee01`, `02:00:C0:FF:EE:01`, or `c0ff`).
- `interface`: a port, by its name or an abbreviation (`Eth1/9`, `Po2`, `Gi1/0/51`), with its subinterfaces.
- `address`: an address or a network (`192.0.2.0/24`, or `192.0.2.0 255.255.255.0`). On `interfaces`, it matches the interfaces on it, so a host's address finds its gateway.
- `vlan`.
- `destination` on `routes`: each device's route for it (the longest match, or a default route), and every route inside it.
- `protocol` on `routes`.

`topology` takes `focus`: the devices, hosts (by address or MAC), networks, or links a question is about. Then it answers with those, every link that touches them, and the nodes at the far ends, without the far nodes' evidence.

An answer bigger than the server allows (`--max-answer`, 20,000 tokens by default for `netgpt-mcp`, a quarter of the context for `netgpt-chat`) isn't sent. The tool refuses it with what it holds and how to ask for less:

> The answer is about 78,169 tokens, more than the 16,384 one answer may have here, so none of it was sent. It holds 1,348 MAC entries: core1.example.net 440, core2.example.net 440, dc1.example.net 235, dc2.example.net 233; by VLAN, 30 136, 254 92, 252 64, 255 58, 80 56, 89 50, 1 46, 2500 36, and 79 others. Ask again for less, with mac (a MAC address or any part of one, in any spelling), vlan, interface, or fewer devices.

Tokens are counted with each digit as one, since qwen's and gemma's tokenizers split numbers into digits and addresses are mostly digits. A table of addresses is 1.6 to 3 characters a token.

`topology` draws the network at one of three layers. At layer 2 (the default) it is the cabling. Each cable is reconciled from both ends, and a link only one end reports is flagged. Each host hangs off the port it is plugged into: ARP says which port an address was heard on, and where a switch is in the way, the switch's MAC table says which of its ports the address is behind. If a switch has forgotten a MAC, the host is drawn behind the switch with no port, and the evidence says why. A router outside the inventory that BGP peers with, such as a carrier's, is one node however many addresses its peers reach it at, since its sessions say which router ID it sent each of them; it is labeled with the sessions' description, and several such routers in one autonomous system are joined by a cloud for it. At layer 3 the graph is the routing in one network instance: routers, the networks their interfaces are on, and the hosts on those networks. Switches drop out, and a network between just two routers is drawn as a link between them. The OSPF view is the routing protocol: the routers that run it and the areas each is in, an adjacency for each pair of neighbors with each end's area, cost, and state, and the networks advertised from passive interfaces. Two OSPF interfaces on one network that aren't full neighbors are drawn as a link too, with what keeps them apart: areas, area types, timers, network types, authentication, or MTUs that differ, a passive end, or a router that doesn't run OSPF there. Two routers that are both passive on a network, such as a pair of gateways for its hosts, both advertise it and aren't meant to be neighbors, so it is drawn as a network they advertise. Where the setting is an interface's own, it says how the other interfaces have it, so the end set unlike the rest is named. Every layer keeps the management network apart from the data plane, and a port that hears several LLDP neighbors (such as a management bridge) becomes one shared segment instead of a mesh of links.

`forwarding_path` walks the routing tables the way the devices do. At each hop it takes the longest matching route, resolves the route's next hop down to an interface (a static route's next hop is often just an address), and follows the cable on that interface to the next device, through any switches in the way. Between two hosts on the same network, no router is involved: the path goes straight across the switch. It reports where the path ends: delivered, or lost, with the reason (no route, a route that drops the packet, a loop, a next hop nothing answers ARP for, or a device it couldn't read). It sends nothing on the network.

`interface_traffic` reads from a poller, not from the devices directly. While a client is connected, NetGPT reads every device's interface counters every 30 seconds (`--poll-interval`; 0 turns polling and the tool off) and keeps the last hour in memory. With `--store postgresql://netgpt@127.0.0.1:5432/netgpt` it keeps them in TimescaleDB instead, across restarts (`pip install -e '.[store]'`; `dev/compose.yml` runs a TimescaleDB, and its password goes in `~/.pgpass`, never in the URL): every poll for a week, 5-minute averages for 90 days, and hourly ones for two years. A rate is the difference between two readings over the time between them. The second poll comes 5 seconds after the first, so there are rates almost at once. A counter that goes backwards was reset (the device restarted, or someone cleared it), and that interval isn't measured, nor is one more than three polls long. A window too long to read poll by poll (past 400 polls, over 3 hours at the default interval) is read from the averages, in 5-minute steps or longer, and each step keeps its busiest interval, so a peak survives the averaging. On SR Linux each port's output queues are polled with it, so a drop is named by its queue and forwarding class (SR Linux also counts queue drops as output errors; NetGPT counts each once, as the queue's).

Each poll reads every device's tables as well: its LLDP neighbors, interfaces, routes, OSPF neighbors and interfaces, BGP sessions, and what it says about itself (its model and software, and when it started). The store keeps a table again only when it reads differently from the last time, leaving out what changes on every read (a neighbor's uptime and dead timer, a device's uptime), so NetGPT keeps a history of what changed and when: a device that restarted started at another time, and one that was upgraded runs another version. A device that can't be reached is a gap in that history, not a change. With TimescaleDB, each distinct table is kept once, and a snapshot for two years after it stopped being current. `--no-history` polls the counters alone.

The model reads the history where it already looks: the answers of those tables' tools say under `changes` what changed in the rows asked for over the last 15 minutes, a sentence each, with when, and `list_devices` says which devices restarted or changed their software. A neighbor that went isn't in `ospf_neighbors` any more, so only `changes` says it was there:

```
less than a minute ago (between 14:01:30 and 14:02:00 UTC): ops-core's OSPF neighbor 10.0.0.1 on ethernet-1/1.0 is gone; it was full.
```

A device's routes that changed alike between the same two reads are one sentence, since a lost neighbor takes every route through it with it:

```
less than a minute ago (between 14:01:30 and 14:02:00 UTC): ops-dc's 12 ospfv2 routes to 10.0.0.1/32, 10.0.0.2/32, ..., and 10.30.10.0/24 are gone; each was via 10.20.0.0 on ethernet-1/1.0.
```

A table's changes follow its filters, so `routes` for a destination says what changed in the routes that forward it. The `changes` tool says the same over any window, for any devices and tables, with when the history begins and any time a device couldn't be read.

`list_devices`, most questions' first call, opens with what is going on in the network, worked out from what NetGPT polls (the API's `events`): a port down or flapping, busy, or counting errors, a cable losing packets, and with the history, an adjacency lost or a device unreachable or restarted. First what goes on now, the earliest begun first, then what was over in the last 15 minutes, a sentence each with when:

```
Going on, began 2 minutes ago, between 14:01:30 and 14:02:00 UTC: ops-core's OSPF neighbor 10.0.0.1 on ethernet-1/1.0 was full, then gone.
Going on, began 2 minutes ago, between 14:01:35 and 14:02:05 UTC: hq-core's ethernet-1/10 counted 767 input errors in 5 polls, the last of them less than a minute ago; hq-core counts the packets it had no route for among its input errors, not only damaged packets.
```

SR Linux counts a packet it has no route for as an input error on the port it arrived on, so when a router loses its routes, the ports its traffic arrives on count errors with nothing wrong with their cables, and the sentence says so. Errors come and go, so a run of them goes on until 5 minutes pass without any, and says when the last were counted.

Those tables' tools, `topology`, `forwarding_path`, and `display` take `at` too, to answer as the network was at a moment: how long ago (`15 minutes ago`), or a time on UTC's clock as the changes give it (`23:38:20`, or `2026-12-11 23:38:20`). Each device's table is as NetGPT last read it then, and the graphs and paths are built from those tables by the same code as now's, so the path traffic took before a route moved is one call. ARP and MAC tables change all the time and aren't kept, so the network then has no hosts, and `arp_table` and `mac_table` refuse a moment. A device NetGPT didn't read then, or couldn't, is an error beside the others. The page labels a view of the past with when it shows ("as it was at 16:17:43"), and leaves its links' traffic out, since the rates are now's.

## Safety model

- **Inventory only.** Tools take device names from the inventory. The model cannot point NetGPT at any other host. `ping_sweep` only covers networks listed under `sweep_networks`, up to /22 from the NetGPT host and /24 from a device.
- **Read-only CLI.** `show` accepts a command only if it starts with an allowed verb, every pipe leads to an allowed filter, and it contains no control characters or chaining syntax. On Cisco IOS this refuses `| redirect`, `| tee`, and `| append`. On SR Linux it refuses `>` redirection. On Junos it refuses `| save` and `| request`. On NX-OS it refuses `>` redirection, `;` between commands, and `| email`, `| tee`, and `| python`. Use a read-only account on the device as well; the policy is the second line of defence, not the first.
- **Every way in has the same limits.** The tools, the page, and the API's commands all go through one engine, so the guard, the inventory, and the sweep limits are the same for an engineer at a frontend as for a model.
- **Credentials stay on the server.** The inventory names an environment variable or a `chmod 600` file for each password, or a `chmod 600` SSH private key. Secrets never appear in tool arguments or results. Over SSH, NetGPT checks each device's host key against a `known_hosts` file and refuses to log in to one that doesn't match.

## Quick start

NetGPT needs Python 3.12 or newer.

```bash
git clone https://github.com/KennethGrace/NetGPT.git
cd NetGPT
pyenv virtualenv 3.12.9 netgpt && pyenv local netgpt
pip install -e '.[dev]'
pytest
```

### A lab to talk to

[`lab/`](lab/) holds a [containerlab](https://containerlab.dev) topology: one Nokia SR Linux spine and two leaves, with static routing across the fabric. A Linux host hangs off leaf1. Behind leaf2 is switch1, an SR Linux node that only bridges, with two hosts on its LAN. The hosts keep traffic flowing with iperf3 ([`lab/traffic.sh`](lab/traffic.sh)), from host1 to host2 and from host3 to host1, at a rate that changes every minute, so the interface counters have something to count. It needs [containerlab](https://containerlab.dev/install/) and Docker:

```bash
sudo containerlab deploy -t lab/netgpt.clab.yml
sudo containerlab deploy -t lab/netgpt.clab.yml --reconfigure   # after changing the topology
```

A freshly deployed lab has empty ARP and MAC tables, so the hosts aren't on the map until something talks to them. Ask NetGPT to sweep the host networks from their leaves ("sweep 192.168.12.0/24 from leaf2"): the sweep fills the tables the map is drawn from. A /24 takes about 45 seconds from a device, since each ping is a command on it. A sweep from the NetGPT host itself is much faster but reaches only the lab's management network, and from there a data-plane network just looks empty.

Use Docker, not podman. Under podman, SR Linux 25.10.5 crashes during boot, and containerlab no longer tests its podman runtime. On RHEL, Docker CE can run alongside podman: remove only the `podman-docker` package (the `docker` alias for podman), not podman itself.

[`lab/inventory.yml`](lab/inventory.yml) already describes the lab. It reads SR Linux's default lab password from a file:

```bash
mkdir -p ~/.config/netgpt && printf 'NokiaSrl1!' > ~/.config/netgpt/srlinux-lab.password
chmod 600 ~/.config/netgpt/srlinux-lab.password
```

A second lab, [`lab/wan/`](lab/wan/), is a WAN routed by OSPF: three sites, HQ, Ops, and a branch, joined by links of 25G, 10G, and 1G. HQ and Ops each have a campus core with a datacenter router off it, and HQ's users sit behind an access switch. Link costs follow speed, so the branch reaches Ops through HQ rather than over its own 1G link. Each site's users send iperf3 traffic to the servers. It runs beside the first lab, on its own management network, and [`lab/wan/inventory.yml`](lab/wan/inventory.yml) describes it:

```bash
sudo containerlab deploy -t lab/wan/wan.clab.yml
netgpt-chat --inventory lab/wan/inventory.yml
```

To see whether NetGPT can troubleshoot, let a gremlin loose in the lab. [`lab/gremlin.py`](lab/gremlin.py) breaks one thing at random: a port shut, an address mistyped, a host's switch port pulled from its LAN, a blackhole route, a routing loop, or a missing route back. It prints only the complaint a user would make ("host2 and host3 can't reach host1"). Several faults share a complaint, so the model has to investigate rather than guess. In the WAN lab, its faults are OSPF's: a cost that sends traffic over the backup link, an area mismatch, an MTU mismatch that leaves an adjacency stuck in exstart, a passive interface, mismatched hello intervals, and a static route that beats OSPF's. Harder ones leave every adjacency up and hide a network with a summary, or break an adjacency in a way only the configuration shows (a stub flag, authentication), and the game can break two at once. Each WAN fault has a usual place and variants elsewhere (either end of any adjacency, another router's static route), each with the complaint its symptoms would bring, and `--anywhere` picks one at random, so a model can't remember its way to the answer. The gremlin writes configuration through the lab's own login; NetGPT stays read-only.

```bash
python lab/gremlin.py break     # then ask NetGPT about the complaint
python lab/gremlin.py reveal    # what the gremlin broke
python lab/gremlin.py repair    # put it back
python lab/gremlin.py check     # dry-run every fault; nothing is committed
python lab/gremlin.py --lab wan break   # OSPF faults in the WAN lab
python lab/gremlin.py --lab wan break --pair   # two at once
python lab/gremlin.py --lab wan break --anywhere   # a fault at a random one of its places
```

[`lab/game.py`](lab/game.py) plays the gremlin's game with a model and keeps score. Each round, the gremlin breaks a fault, and the model gets the complaint in a fresh conversation and investigates with NetGPT's tools. The game then puts the lab back and waits for it to answer again. A judge model reads each answer beside what the gremlin broke. It names the devices the answer blames, and whether it hedges between causes, then decides: found, partly, or missed. An answer that blames another device, or hedges, has missed, however much it says along the way. One that blames the right device and an innocent one as well is at most partly right. The judge can be wrong too, so the scoreboard keeps every answer and the judge's reasons, for reading, and each answered round's whole conversation goes to `lab/.transcripts/`.

```bash
python lab/game.py --model gemma4:26b --ollama http://127.0.0.1:11434   # each fault once, in random order
python lab/game.py --scoreboard --answers
python lab/game.py --rejudge --model gemma4:26b --ollama http://127.0.0.1:11434   # judge every round again
```

### Connect a client

The repository's [`.mcp.json`](.mcp.json) registers the server with Claude Code when it runs from the repository root. For other clients, the command is:

```bash
python -m netgpt --inventory lab/inventory.yml
```

`netgpt-engine` (see [The API](#the-api)) serves the same tools over HTTP at `/mcp`, for a client on another machine, or several clients at once. They read the devices live, as over stdio, and `interface_traffic` is there while the engine polls, which it does for as long as it runs. Send the engine's token as a bearer token (or an access token from its issuer: [Logging in with Keycloak](#logging-in-with-keycloak)). In Claude Code, a configuration that reads it from the environment, rather than keeping it in the file:

```json
{"mcpServers": {"netgpt": {"type": "http", "url": "http://127.0.0.1:8081/mcp",
  "headers": {"Authorization": "Bearer ${NETGPT_ENGINE_TOKEN}"}}}}
```

An engine that takes Keycloak's tokens (`--issuer`) has MCP clients log in instead: a 401 names its resource metadata (`/.well-known/oauth-protected-resource/mcp`), which says where to log in and which scope to ask for. Claude Code logs in through the realm's `claude-code` client, with its callback on port 8182:

```bash
claude mcp add --transport http --client-id claude-code --callback-port 8182 netgpt-engine http://127.0.0.1:8081/mcp
```

Then `/mcp` in Claude Code, and Authenticate: a browser opens Keycloak's sign-in page, and after it Claude Code keeps the tokens and renews them itself.

Each request stands on its own (stateless streamable HTTP, answered with JSON), so a client carries on across the engine's restarts. A request the engine refuses before the tools see it (no login, or a malformed answer limit) gets a JSON-RPC error saying why. Listening on loopback, `/mcp` refuses a request that names any other host, so a web page can't reach it by rebinding its own name to 127.0.0.1.

`--max-answer` sets the tools' answer limit, as it does for `netgpt-mcp`. A client that knows how much its model can take asks for its own in a `NetGPT-Max-Answer` header, in tokens (0 for no limit). A client that can show what the model draws, such as netgpt-chat's page, uses `/mcp/display` instead, which also offers `display`, and `chart` while the engine polls.

### Chat with a local model

`netgpt-chat` builds the server in-process and runs the tool-calling loop against a model served by Ollama. Tool calls show up as they happen, and errors (such as a refused command) are always shown.

```bash
netgpt-chat --inventory lab/inventory.yml                               # interactive; /reset clears, Ctrl-D quits
netgpt-chat --inventory lab/inventory.yml "What is cabled to spine1?"   # one question per argument
```

The chat counts the conversation against its context (`--context`, in tokens). One tool answer may have a quarter of it. If an answer would leave the model no room to reply, the chat drops it and tells the model to ask for less, rather than sending Ollama a conversation it would cut the question out of.

The default model, `gemma4:e4b`, runs on CPU alone: about 14 tokens/s on 16 threads of a Xeon Gold 6242, using 10 GB of RAM at its full 128K context. `--model` picks any other model with tool support.

The chat lets the model think before each reply when the model supports it. That is slow on CPU, but small models need it for anything multi-step. On the lab, gemma4:e4b answered "find the host behind leaf2 and check that leaf1 can reach it" and "trace the path from host1 to host2" correctly 4 times out of 4 with thinking, taking about 3 minutes per question, and 0 times out of 4 without, at about 25 seconds per question. `--no-think` is fine for single lookups such as "what is cabled to spine1?".

With `--engine URL`, the chat uses a `netgpt-engine` instead of building the server itself: the engine's inventory, its tools over HTTP, and its polling. It logs in with the engine's token from `$NETGPT_ENGINE_TOKEN`, or as a client of the engine's issuer with `--engine-credentials` ([Logging in with Keycloak](#logging-in-with-keycloak)). The chat reads no device and polls nothing, so however many chats and pages use one engine, its store has one poller. The chat still asks for the answer limit its own context allows.

```bash
NETGPT_ENGINE_TOKEN=... netgpt-chat --engine http://127.0.0.1:8081 --web 127.0.0.1:8080
```

To keep Ollama off the GPUs entirely, for example while they're busy training, run a separate CPU-only instance. Hide the GPUs from both CUDA and Vulkan, since Ollama finds them through either:

```bash
CUDA_VISIBLE_DEVICES=-1 GGML_VK_VISIBLE_DEVICES=-1 OLLAMA_VULKAN=false \
  OLLAMA_HOST=127.0.0.1:11435 ollama serve   # OLLAMA_MODELS=... to share another instance's models
netgpt-chat --ollama http://127.0.0.1:11435 --threads 16 --inventory lab/inventory.yml
```

### In a browser

`netgpt-chat --web [HOST:]PORT` serves the same chat as a web page. The page is a drafting table with the network laid out on it, and the conversation is a sheet of paper lying on the table's left. The model's thinking streams in as it happens, each tool call shows what it asked of which devices, and a reload picks the conversation back up. The page loads nothing from outside the server, fonts included, so it works on an air-gapped network.

```bash
export NETGPT_WEB_TOKEN=$(python -c 'import secrets; print(secrets.token_urlsafe(24))')
netgpt-chat --inventory lab/inventory.yml --web 10.0.0.5:8080
```

Anyone who can load the page can query the network, so every request needs a sign-in. With `--sign-in FILE`, people sign in through Keycloak as themselves ([Logging in with Keycloak](#logging-in-with-keycloak)). Otherwise the page has a token: `$NETGPT_WEB_TOKEN` if set, otherwise a random one. At startup, netgpt-chat prints a link that carries the token, and opening it swaps the token for an HttpOnly cookie. With `--engine`, the page reads the engine's API through the chat, which swaps the page's token for the engine's, so the engine's token never reaches the browser. The page is plain HTTP, so bind it to an address only trusted machines can reach, such as a VPN address or 127.0.0.1 behind an SSH tunnel. There is one conversation, and it answers one question at a time.

The **(i)** beside the model's name says which NetGPT this is and what it runs: the version, the model and its context, and the devices by platform. Its **Report an issue** link opens a GitHub issue with those already filled in. The model knows too: ask it what this is, and it says which NetGPT and which model you are talking to.

To work on the page without a model, `python lab/preview_page.py` serves it against a real inventory (the WAN lab's, by default) with a scripted model, whose canned answers call the real tools and stream at a reading pace. `--engine URL` stands it on a `netgpt-engine` instead, as `netgpt-chat --engine` does, and `--sign-in FILE` signs people in through Keycloak.

#### The map and the conversation, tied together

Every device has a color: seven tones in a fixed order, from a palette checked for color-blind readers against both the light table and the dark one. Devices are colored tokens on the table, and what hangs off a device (its hosts, its LLDP neighbors, its networks) wears the device's color. Every node is labeled too, so color is never the only way to tell them apart.

Wherever the conversation names something the map has (a device, a host's address, a network, a MAC address in any spelling, a port written after its device, or a link written `a--b`), the name wears its color. Point at the name and a thread runs across the page to the thing on the map, which lights up while the rest of the map steps back, its neighbors half lit. Click it to select it. Point at a node on the map and threads run the other way, to every mention of it in sight, and the rail beside the conversation marks where the rest are, a click away. The inspector says how often its subject came up, and offers to ask about it or to focus the map on it.

While a tool call runs, the devices it is asking ripple on the map, and its card in the conversation says what it is doing.

#### The map

When the page opens, before you ask anything, the map shows the whole network, read from [the API](#the-api) like any other frontend would, at the layer you pick: **Cabling** (layer 2), **Routing** (layer 3), or **OSPF**. After that, the model draws on it, with a tool only the page offers: `display`. When a picture helps, such as for the topology, where a host is attached, or the path between two points, the model calls `display`. It draws the whole network from the devices' own tables, at layer 2 (cables, switches, and the port each host is on), at layer 3 (routers and the networks between them), or as OSPF sees it (each end of an adjacency labeled with its cost, each area but the backbone in its own color, and a link with a problem dashed in red), and it chooses which parts to focus on and highlight. Focused nodes move to the middle, and the rest of the network stays on the map, dimmed and pushed aside. What the model highlights is marked in highlighter. The model can't draw anything the devices didn't report, and every name it uses is checked against the graph first. Click a node or link to see the evidence for it, on a card edged in its color. Each view leaves a card in the conversation, with the view in miniature, that brings it back.

On a big network the map shows only the devices' names and those of the routers outside the inventory that BGP knows, and what is highlighted, pointed at, or selected; the rest are named when the pointer is on them, along with their neighbors.

On a wide screen the map is the table beside the conversation. On a phone they take turns on the whole screen: the header's **Map** button switches to the map, and **Chat** switches back. A new view doesn't take over the screen while an answer is coming. A dot on the button says something new is on the other side.

Given a path (a source and a destination), `display` traces it through the routing tables and highlights it hop by hop, numbering the hops on the map, with the route each device used. At layer 2 the path runs through the switches, out the port each one bridges it to. At layer 3 it crosses the networks instead. Where a path is lost, the device that loses it turns red, with the reason.

The layout is a force simulation ([d3-force](https://d3js.org/d3-force), included in the package): nodes repel each other and links act as springs. A view changes the forces, not the nodes, so moving from one view to the next glides the network into its new shape.

You can pin nodes to lay the map out your way: say, a border leaf on top with the other leaves in a row below. A node you drag stays where you drop it, and the forces arrange everything else around it. Dropped near another pinned node's row or column, it snaps into line. Double-click a node to pin it where it is, or to let it go; the inspector has the same switch, plus "Unpin all". Pins are yours, not the model's: they hold across views, are kept per plane, and are saved in your browser.

#### Charts

When NetGPT polls (it does unless `--poll-interval 0`), the page also offers `chart`. Asked how busy something is, the model charts ports' traffic, utilization, or errors over the last minutes, or days with TimescaleDB, right in the conversation. A chart of a long window plots averages (5-minute ones over 6 hours, 30-minute ones over a week), and its caption says which. It names ports as `device:port`, a link as `leaf1--spine1`, or a device for all its ports. Each port's line wears the color of the device at the far end of its link, as that device is on the map (or, when two lead to one device, a color of its own), with in drawn solid and out dashed. A chart keeps updating with every poll while it is on the page. Hovering shows every line's value at one poll, and the Data table under each chart has the same numbers.

#### Traffic on the map

The **Devices** button among the map's controls opens a card in the inspector's place: each device, its role and address, its model and software, and how long it has been up, as NetGPT last read them (pointing at the uptime says since when, on your clock). A device NetGPT couldn't read says why. Each name wears its color and is tied to the map like a name in the conversation, and choosing a row selects the device, whose inspector says the same and leads back to the list. `list_devices` reads the same facts from the history when NetGPT keeps it, so neither the card nor the model's first call waits on the devices; a device the history hasn't read yet is asked then, for 10 seconds at most.

While NetGPT polls, the card opens with what is going on in the network: the events the model reads first in `list_devices` (a port down or flapping, busy, or counting errors, a cable losing packets, an adjacency lost, a device unreachable or restarted), each with when it began on your clock, then what was over in the last 15 minutes. The **Devices** button counts what is going on (⚠ 2), and the map marks each where it is: ⚠ beside the name of each device it is at, and the link at its port in the warning color, with its ports named. Choosing an event selects where it is, and the inspector says each of its events, with the readings that showed it.

While NetGPT polls, the map draws each link's traffic the way a network weathermap does. Beside the link runs a lane for each direction, on the right as the traffic travels, ending in an arrowhead. A lane's color is its share of the port's speed, from light (under 10%) to dark (75% or more), and focused links are labeled with their rates. A port that counted errors in the last 5 minutes gets ⚠ and the count beside its name. Select a link to read both directions in words, with a chart of the port; select a device to chart its ports on the map. The **Traffic** button hides it all, and the page remembers that choice.

## Inventory

```yaml
credentials:
  lab-readonly:
    username: netgpt
    password_env: NETGPT_LAB_PASSWORD        # or: password_file: ~/.config/netgpt/lab.password
  junos-key:
    username: netgpt
    ssh_key_file: ~/.config/netgpt/netgpt_ed25519
devices:
  - name: core1
    host: 10.0.0.1
    platform: nokia_srlinux
    credentials: lab-readonly
    role: core
    tls_ca: certs/lab-ca.pem                 # optional; relative paths resolve against this file
  - name: access1
    host: 10.0.0.2
    platform: juniper_junos
    credentials: junos-key
    known_hosts: ~/.config/netgpt/known_hosts  # optional; the default is ~/.ssh/known_hosts
sweep_networks:
  - 10.0.0.0/24
```

## Platforms

| Platform        | Transport           | Status                                                                 |
|-----------------|---------------------|------------------------------------------------------------------------|
| `nokia_srlinux` | JSON-RPC over HTTPS | All tools verified against SR Linux 25.10.5 in the lab. The tests replay responses recorded there. The OSPF tools are verified against the WAN lab, and `bgp_sessions` against the enterprise lab. |
| `juniper_junos` | NETCONF over SSH    | Every tool but `ping` and `ping_sweep`, verified against Junos 23.4R2 on a QFX5120 and two EX4400s, and the OSPF tools against vJunos-switch 23.2 and vJunosEvolved 26.2 in the enterprise lab. The tests replay replies recorded there, the switches' renamed. |
| `cisco_nxos`    | CLI over SSH, `\| json` | Every tool but `ping`, `ping_sweep`, and `bgp_sessions`, verified against NX-OS 7.0(3)I7(7) on two Nexus 9396PXs and 7.3(8)N1(1) on two Nexus 5548UPs. The tests replay replies recorded there, trimmed and made anonymous. |

Platform names match containerlab node kinds where there is one. `juniper_junos` and `cisco_nxos` are for hardware, which has none.

NetGPT keeps no more than two SSH connections open to one device at a time, so a graph that asks every table of every device at once doesn't take a shared switch's VTY lines from the people who use it.

On Junos, give NetGPT a user in the built-in `read-only` class, with an SSH key:

```
set system login user netgpt class read-only
set system login user netgpt authentication ssh-ed25519 "ssh-ed25519 AAAA... netgpt@host"
```

That class can't read the configuration, so the device refuses `show configuration`. To let NetGPT read it, give the user a class with `view-configuration` as well:

```
set system login class netgpt-ro permissions [ view view-configuration ]
set system login user netgpt class netgpt-ro
```

Junos hides secret statements, such as passwords and keys, from that class, but not comments. The Mist agent writes its device secret into a comment in the configuration, so a model reading a Mist-connected switch's configuration reads that secret too.

Interfaces and routes include IPv6 on Junos, but `topology` and `forwarding_path` still work in IPv4 only. Junos's NETCONF `<command>` ignores pipes, so NetGPT applies `match`, `except`, `find`, `count`, `last`, and `trim` to the output itself, and asks Junos for XML or JSON for `| display xml` and `| display json`.

To record new fixtures from Junos devices, list them in an inventory, and list each real name and address with a stand-in in a YAML file kept outside the repository:

```bash
python lab/record_junos.py --inventory my-junos.yml --rename my-renames.yml
```

On NX-OS, the built-in `network-operator` role reads everything but the configuration. To let NetGPT read that too, and to keep it from opening sessions to other hosts, give it a role of its own, with an SSH key (NX-OS checks the highest-numbered rule first):

```
role name netgpt-ro
  rule 1 permit read
  rule 2 permit command show running-config
  rule 3 permit command show running-config *
  rule 4 permit command show startup-config
  rule 5 deny command telnet *
  rule 6 deny command ssh *
username netgpt role netgpt-ro
username netgpt sshkey ssh-rsa AAAA... netgpt
```

The role refuses `ping` until a rule permits it, which is why `ping` isn't on NX-OS yet. NX-OS answers most show commands as JSON, and runs each command on an exec channel of its own, so nothing is scraped from a prompt. Some releases (7.0(3)I7 on a Nexus 9000) can't turn every reply into JSON, so NetGPT then asks for `| xml`, which the JSON is made from. NX-OS keeps its VLANs in the default network instance, so a switch port bridges there, and each MAC entry names its VLAN. A port in a port-channel names it (`aggregate`), and the topology follows a MAC table's port-channel to the cables of its members, where LLDP is heard.

To record fixtures from NX-OS devices, list them in an inventory, and their names with stand-ins in a YAML file kept outside the repository. The network may be one other people use, so the recorder keeps a few rows of each kind in each table, moves every address into 198.18.0.0/15 and every MAC to a locally administered one, calls every other system neighbor-N, and blanks descriptions:

```bash
python lab/record_nxos.py --inventory my-nexus.yml --rename my-renames.yml
```

## The schema

[`schema/netgpt.schema.json`](schema/netgpt.schema.json) is the JSON Schema of every record NetGPT sends outside itself: the views the map draws, charts and the map's traffic, and the records the tools return, each under `$defs` by name. It is for programs that read NetGPT without being written in Python, such as a frontend in another repository: generate types from it instead of writing them by hand. Every property is always sent, so the schema marks every one required, and one that can be empty is null. Its `version` is the NetGPT version that wrote it.

`netgpt-schema` writes it from the same pydantic models that make the records, and a test fails when the repository's copy and the code differ, so a change to what NetGPT sends shows up in a diff:

```bash
netgpt-schema --out schema/netgpt.schema.json
```

Over MCP, each tool also publishes its own output schema, from the same models.

## The API

The engine's API is at `/api/v1/`, for programs: a frontend in another repository, or a script. `netgpt-engine` serves it with no model behind it, polling the counters for as long as it runs, and serves the MCP tools beside it at `/mcp` ([Connect a client](#connect-a-client)):

```bash
export NETGPT_ENGINE_TOKEN=$(python -c 'import secrets; print(secrets.token_urlsafe(24))')
netgpt-engine --inventory lab/wan/inventory.yml --listen 127.0.0.1:8081   # --store postgresql://... to keep the counters
```

`netgpt-chat --web` serves the same API beside its page, with the page's token: its own engine's, or with `--engine`, the engine's passed through. Every route answers with a record from [the schema](#the-schema) (reads answer GET, and commands POST), and needs a login, sent as `Authorization: Bearer <token>`: the token (`$NETGPT_ENGINE_TOKEN` for `netgpt-engine`, or a random one it prints at startup), or an access token from the engine's issuer ([Logging in with Keycloak](#logging-in-with-keycloak)). The signed-in page's cookie works too. A chat with an engine of its own polls as well as `netgpt-engine` does, so give each its own `--store` (two pollers on one store count errors twice), or point the chat at the engine with `--engine`.

| Route | Answers with |
|---|---|
| `devices` | The inventory's devices, each with what it says about itself (`system`), why that isn't known for any it isn't, and which restarted or changed their software lately. It opens with `events`: while NetGPT polls, what is going on in the network and what was over in the last 15 minutes, a sentence each, as the model reads them. |
| `topology?layer=l2\|l3\|ospf&plane=data\|management\|all&network_instance=default&focus=…&at=…` | `Topology`: the network as one graph, or the part of it around the nodes in focus. |
| `path?source=…&destination=…&network_instance=default&at=…` | `ForwardingPath`: the way packets go, read from the routing tables. |
| `view?layer=…&focus=…&highlight=…&source=…&destination=…&title=…&at=…` | `View`: the graph with your focus and highlight (each repeated for several names), and a path if you give its two ends. |
| `tables/<table>?device=…` | One table's rows from every device, or those named: `lldp_neighbors`, `interfaces`, `mac_table`, `arp_table`, `routes` (with `network_instance`), `bgp_sessions`, `ospf_neighbors`, `ospf_interfaces`, or `system` (`SystemInfo`: what each device says about itself). Each takes its tool's filters, each repeated for several values: `mac_table?vlan=80&interface=Eth1/32`. The tables NetGPT keeps the history of add `changes`, what changed lately in the rows asked for. |
| `traffic?device=…&minutes=5` | `Traffic`: every polled port's latest rates and recent errors. |
| `chart?port=…&metric=traffic\|percent\|errors&minutes=15` | `Chart`: ports' rates over the window, with links named `device--device`. |
| `changes?device=…&table=…&minutes=60` | `Changes`: what changed in the tables over the window, each change with the row as it was and is, the fields that changed, and the two reads it came between; and the gaps. Only while NetGPT keeps the history. |
| `events?device=…&minutes=60` | `Events`: what happened on the network over the window, oldest first: a port that went down, flapped, ran over 80% of its speed one way, or counted errors in more than one poll; a cable that lost more than its margin over 5 minutes at two polls in a row; an OSPF adjacency that left full or a BGP session that left established; a device that couldn't be read or restarted. Each says the readings on either side of it, when it ended (null while it goes on), and the readings that showed it. The counters are read poll by poll, so it reaches back at most 400 polls. Only while NetGPT polls. |
| `schema` | The schema itself. |

While NetGPT keeps the tables' history, the topology, path, view, and table routes take `at`, a moment, and answer as the network was then ([Tools](#tools) says how to name one); a view says its moment in `at`.

```bash
curl -H "Authorization: Bearer $NETGPT_ENGINE_TOKEN" 'http://127.0.0.1:8081/api/v1/path?source=branch&destination=10.20.100.10'
```

Devices' answers are shared: one is reused for up to a poll interval (30 seconds), requests that arrive together wait for one read, and the `Age` header says how old the oldest answer behind a response is. `Cache-Control: no-cache` reads every device again. A frontend redrawing every poll then doesn't log in to every device each time; the model's tools always read live. A request NetGPT won't answer gets `{"error": …}` saying why, with the names it would accept: 400 for the request, 401 without the token, and 404 for a route that isn't one. There is no CORS: a browser app on another origin should reach the API through its own backend, which keeps the token out of the browser.

Commands answer POST, with a JSON body, and run every time they're sent, through the same guard and limits as the model's tools: an engineer at any frontend can do what the model can.

| Route | Body | Answers with |
|---|---|---|
| `show` | `device`, `command` | `CommandOutput`: one read-only command's output. The guard refuses anything else, before the device is asked. |
| `ping` | `device`, `destination`, `count` (3), `network_instance` | `PingResult`. |
| `ping_sweep` | `network`, `device` (or none, for the NetGPT host), `network_instance`, `count`, `timeout` | The addresses that answered, as `{items, errors}`. Only networks inside the inventory's `sweep_networks`. |

```bash
curl -H "Authorization: Bearer $NETGPT_ENGINE_TOKEN" -H 'Content-Type: application/json' \
  -d '{"device": "branch", "destination": "10.20.100.10"}' http://127.0.0.1:8081/api/v1/ping
```

A command the guard or the limits refuse is a 400, a device that fails it a 502, and one whose platform can't run it yet (such as `ping` on Junos) a 501. A command's body has to be JSON, so a form on another site can't send one.

### Logging in with Keycloak

Instead of one shared token, `netgpt-engine` can take access tokens from an OpenID Connect issuer, where people and programs each log in as themselves, and their tokens expire. `dev/compose.yml` runs Keycloak for development on 127.0.0.1:8180, and `dev/keycloak.py` makes its `netgpt` realm:

```bash
# KC_BOOTSTRAP_ADMIN_USERNAME and KC_BOOTSTRAP_ADMIN_PASSWORD go in ~/.config/netgpt/keycloak.env (chmod 600)
podman compose -f dev/compose.yml up -d keycloak
python dev/keycloak.py        # the realm, a client for each program, and you; run again, it changes nothing
netgpt-engine --inventory lab/wan/inventory.yml --issuer http://127.0.0.1:8180/realms/netgpt
netgpt-chat --engine http://127.0.0.1:8081 --engine-credentials ~/.config/netgpt/keycloak-netgpt-chat.json \
    --sign-in ~/.config/netgpt/keycloak-netgpt-chat.json --web 127.0.0.1:8080
```

The script makes:

- A client for each program (`netgpt-chat`, `xspace`). It writes each one's login (the issuer, the client ID, and its secret) to `~/.config/netgpt/keycloak-CLIENT.json` (chmod 600), and prints none of it. The chat trades the login for an access token, and gets a new one shortly before it expires (Keycloak's last 5 minutes).
- You, by username alone (the realm asks for no name or email), with a password it makes up in `~/.config/netgpt/keycloak-user.password`.
- NetGPT's two roles, which Keycloak writes into each access token: `netgpt-viewer` reads the network (the tables, graphs, paths, traffic, and charts), and `netgpt-operator` also runs commands on its devices (`show`, `ping`, `ping_sweep`). You and `netgpt-chat` are operators (`--role` for you), and `xspace`, whose proxy only reads, is a viewer.
- The page's sign-in, through `netgpt-chat`'s client: the authorization code flow with PKCE, back to the page at each address given with `--page` (by default http://127.0.0.1:8080), which are added to those the client has.
- A public client for MCP clients a person logs in through (`claude-code`): the authorization code flow with PKCE, back to a callback on the person's machine at port 8182 (`--callback-port`). A login lasts 7 days without use and 30 at most, so an MCP client's refresh token outlives a break (Keycloak's defaults are 30 minutes and 10 hours).
- A client scope that writes the engine's URL (`--engine`, by default http://127.0.0.1:8081) into every token's audience. Keycloak can't yet bind a token to the server a client names without an experimental feature, so the scope does it.

The engine takes a token only if it comes from the issuer, is signed with a key the issuer publishes, hasn't expired, and has the engine's own URL in its audience (`--audience`, by default the address the engine listens on). It fetches the issuer's keys at startup, and again only when a token names a key it hasn't seen, so Keycloak isn't asked anything for each request. A refusal says what was wrong: the token expired, is for another service, or names another issuer. Keycloak names itself after the address it was reached at, so the compose file fixes that address (`KC_HOSTNAME`), and the engine's `--issuer` has to be the same URL. With `$NETGPT_ENGINE_TOKEN` set too, the engine also takes that token, for programs not moved to Keycloak yet. With `--issuer` and no token, it takes nothing else.

A token also needs one of NetGPT's roles. One with neither is refused (403), saying which to give; a viewer's command is refused (403 from the API, a failed tool call over MCP) with the role it needs. A viewer's MCP client isn't offered the commands at all, and the server's instructions tell its model why, so it spends no reply on one; the page doesn't offer them to the model answering a viewer's question either. The engine logs who ran each command, and who was refused one, to stderr, however quiet the rest of its logging is:

```
2026-12-10 18:30:14 xspace was refused show on hq-core
2026-12-10 18:30:18 ada ran show on hq-core: show version
```

The engine's own token, and the page's, may do everything. A person needs a role to sign in to the page too, and with an engine of its own, the page holds the model's tool calls to the role of whoever asked the question.

With `--sign-in`, the page sends anyone not signed in to Keycloak, and Keycloak sends them back with a one-time code. The page's server trades the code for the person's tokens, keeps them in memory, and gives the browser a session cookie, named after the page's port so that two pages on one machine don't share it: the browser never holds a token. When the access token expires, the server renews it before it answers, so someone signed out at Keycloak is signed out of the page within one access token's life. A restart of the page signs everyone out of it, but signing in again needs no password while Keycloak's own session lasts. The **(i)** card says who is signed in, and its **Sign out** link signs out of Keycloak too. With `--engine`, a person reaches the engine as themselves: the page's API, and the tools the model calls answering their question, carry their own access token. The chat's own login is for what no person asked for. Everyone signed in shares the page's one conversation.

Keycloak sends the browser to the address it is fixed at (`KC_HOSTNAME`), so a browser on another machine needs to reach Keycloak there as well as the page: through the same tunnel, say, or with Keycloak fixed at an address that machine reaches.

## Legacy web app (v0.3)

The original 2023 NetGPT, a React chat interface and a FastAPI backend built on OpenAI's first function-calling API, with Keycloak authentication, is kept for reference at the tag [`v0.3.6g`](https://github.com/KennethGrace/NetGPT/tree/v0.3.6g). **Do not deploy it:** the v0.3 API accepts requests with any bearer token, because token validation errors are logged but never rejected.
