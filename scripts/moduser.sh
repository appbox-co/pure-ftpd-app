#!/usr/bin/env bash

EXPECTED_ARGS=4
E_BADARGS=65

if [ $# -ne $EXPECTED_ARGS ]
    then
    echo "Usage: `basename $0` <username> <password> <restricted folder> <read only>"
    exit $E_BADARGS
fi

if [ "$(id -u)" != "0" ]; then
   echo "This script must be run as root" 1>&2
   exit 1
fi

USERNAME=${1}
PASSWORD=${2}
RESTRICTED_FOLDER=${3}
READ_ONLY=${4}

# A read-only user (uid 1001, group 1000) can read the main user's files but
# not write them, so its folder must belong to the main user before it logs in.
# If the folder cannot be created (the top of the FTP folder belongs to the
# host, not the container), the user is still changed and can log in once the
# folder exists.
/scripts/makehome.sh "${RESTRICTED_FOLDER}"

if [[ ${READ_ONLY} == '1' ]]
    then
    pure-pw userdel "${USERNAME}" -m -f /etc/pure-ftpd/passwd/pureftpd.passwd
    printf '%s\n%s\n' "${PASSWORD}" "${PASSWORD}" | pure-pw useradd "${USERNAME}" -f /etc/pure-ftpd/passwd/pureftpd.passwd -m -d "/home/ftpusers/default/${RESTRICTED_FOLDER}" -u 1001 -g 1000
else
    pure-pw userdel "${USERNAME}" -m -f /etc/pure-ftpd/passwd/pureftpd.passwd
    printf '%s\n%s\n' "${PASSWORD}" "${PASSWORD}" | pure-pw useradd "${USERNAME}" -f /etc/pure-ftpd/passwd/pureftpd.passwd -m -d "/home/ftpusers/default/${RESTRICTED_FOLDER}" -u 1000 -g 1000
fi

pure-pw mkdb /etc/pure-ftpd/pureftpd.pdb -f /etc/pure-ftpd/passwd/pureftpd.passwd