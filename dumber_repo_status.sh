#!/bin/sh

for repo in `repo list -a -p`; do
	IS_DUMBER=`git -C $repo remote -v | grep -e DumberOS -e miki151`
	if [ "$IS_DUMBER" != "" ]; then
		echo "Dumber repo $repo"
		LAST_COMMIT=`git -C $repo log --decorate=short | head -n 1`
		echo $LAST_COMMIT
		git -C $repo status --short
	fi
done
