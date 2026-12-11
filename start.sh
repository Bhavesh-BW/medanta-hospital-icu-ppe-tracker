#!/usr/bin/env bash
echo "Starting Harley's - Kitchen Hygiene on http://localhost:8186..."
cd "$(dirname "$0")/backend"
python3 ppe_tracker.py
