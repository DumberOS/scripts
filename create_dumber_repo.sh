#!/bin/sh

git checkout -b lineage-21.0
REMOTE_NAME=`git remote -v | head -n 1 | cut -d"/" -f 5 | cut -d" " -f 1`
echo $REMOTE_NAME
gh repo create DumberOS/$REMOTE_NAME --public
git remote set-url github git@github.com:DumberOS/$REMOTE_NAME.git
git push github lineage-21.0

