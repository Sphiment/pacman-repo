#!/bin/sh
# web-server looks for static/ and server/ in its working directory.
cd /usr/lib/moonlight-web-stream && exec ./web-server "$@"
