#!/bin/sh
# Auth is off so that the fixed fake key pair `aef` writes is accepted.
aws-emulator -p 9297 --auth off --telemetry off &
ca="$HOME/.aws/emulator/9297/ca.pem"
while [ ! -s "$ca" ]; do sleep 0.1; done
exec socat TCP-LISTEN:9298,fork,reuseaddr "OPENSSL:127.0.0.1:9297,cafile=$ca"
