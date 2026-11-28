#!/usr/bin/env bash
# Usage: makehome.sh <folder under /home/ftpusers/default>
#
# Creates the folder, and any missing folder above it, as the main FTP user
# (1000:1000) with mode 755. Folders that already exist keep their owner and
# mode.
#
# pure-ftpd no longer runs with -j, which created a missing home folder as
# the user logging in. For a read-only user (uid 1001) that gave it its own
# writable folder, and the main user could not delete what it uploaded there.

set -eu

base=/home/ftpusers/default
folder=${1-}

IFS=/ read -r -a parts <<<"${folder}"
for part in "${parts[@]}"; do
    if [[ ${part} == .. ]]; then
        echo "makehome.sh: '..' is not allowed in ${folder}" >&2
        exit 1
    fi
done

# mkdir runs as the main user, so what it creates belongs to that user, and
# it cannot create anything the main user could not, such as a folder at the
# far end of a symlink that leads out of the FTP folder, or one inside a
# folder the main user cannot write to (for example one -j made for uid 1001).
umask 022
setpriv --reuid=1000 --regid=1000 --clear-groups mkdir -p -- "${base}/${folder}"
