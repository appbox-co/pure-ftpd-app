#!/usr/bin/env bash
# Usage: makehome.sh <folder under /home/ftpusers/default>
#
# Creates the folder, and any missing folder above it, owned by the main FTP
# user (1000:1000) with mode 755. Folders that already exist keep their owner
# and mode.
#
# pure-ftpd no longer runs with -j, which created a missing home folder as
# the user logging in. For a read-only user (uid 1001) that gave it its own
# writable folder, and the main user could not delete what it uploaded there.

set -eu

base=/home/ftpusers/default
folder=${1-}

make_dir() {
    mkdir -m 755 "$1"
    chown 1000:1000 "$1"
}

IFS=/ read -r -a parts <<<"${folder}"
for part in "${parts[@]}"; do
    if [[ ${part} == .. ]]; then
        echo "makehome.sh: '..' is not allowed in ${folder}" >&2
        exit 1
    fi
done

path=${base}
[[ -e ${path} || -L ${path} ]] || make_dir "${path}"
for part in "${parts[@]}"; do
    [[ -z ${part} || ${part} == . ]] && continue
    path=${path}/${part}
    [[ -e ${path} || -L ${path} ]] || make_dir "${path}"
done

if [[ ! -d ${path} ]]; then
    echo "makehome.sh: ${path} is not a folder" >&2
    exit 1
fi
