#!/usr/bin/env bash
# usage: run_migration_checks.sh <repo root> <base git ref> [--annotate]
# Both migration checks on a tree that holds the change merged into <base> (MIP-1098, MIP-4089):
# one leaf migration per app, and new migrations that leave the live version working.
# exit 0: both pass.  exit 1: one failed.  exit 2: one could not read.
set -u
here=$(dirname "$0")
python3 "$here/check_migration_leaves.py" "$1"; leaves=$?
python3 "$here/check_migration_compat.py" "$1" --base "$2" "${@:3}"; compat=$?
if [ "$leaves" -gt 1 ] || [ "$compat" -gt 1 ]; then exit 2; fi
if [ "$leaves" -eq 1 ] || [ "$compat" -eq 1 ]; then exit 1; fi
exit 0
