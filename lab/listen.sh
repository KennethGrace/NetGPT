#!/bin/sh
# An iperf3 listener that comes back, for traffic.sh's clients. containerlab starts
# it in the background on the servers at deploy (host1 and host2 in netgpt.clab.yml,
# the servers in wan/wan.clab.yml), and it runs until the lab is destroyed.
#
# A listener started with iperf3 -s -D exits now and then and nothing starts it
# again: a month after the WAN lab was deployed, both of hq-srv1's had gone and one of
# ops-srv1's, and three of its four flows had stopped. So each test gets a listener
# of its own (-1), and a new one starts when it ends, however it ends.
#
#   sh /listen.sh          # port 5201
#   sh /listen.sh 5202

port="${1:-5201}"
while true; do
    iperf3 -s -1 -p "$port" > /dev/null 2>&1
    sleep 1
done
