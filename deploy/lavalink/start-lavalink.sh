#!/bin/bash
cd "$(dirname "$0")"
nohup java -jar Lavalink.jar >> lavalink.log 2>&1 &
echo started $!
