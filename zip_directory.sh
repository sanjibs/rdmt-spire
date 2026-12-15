#!/bin/bash

# USAGE: .zip_directory.sh

# reinstall rdmt-spire to get latest version
mkdir tmp-pip-dir
pip install -e . --no-dependencies --no-cache-dir --target tmp-pip-dir --quiet
PACKAGE_VERSION=$(pip show rdmt-spire | grep Version | awk '{print $2}')
echo "PACKAGE_VERSION=$PACKAGE_VERSION" > version.env
chmod +x version.env

# clean up the temporary installation
rm -r tmp-pip-dir

# move out a directory and clean any old zip files
cd ..
rm rdmt-spire-4-aws.zip
rm rdmt-spire-4-aws-alembic.zip

# Build an exclude list from everything git ignores (.gitignore, nested
# .gitignore files, and global excludes), prefixed for the zip paths.
# sed prefixes each path with rdmt-spire/ (since zipping happens from the parent dir) 
# and turns directory entries like misc/ into zip glob patterns misc/*.
(cd rdmt-spire && git ls-files --others --ignored --exclude-standard --directory) \
    | sed -e 's|^|rdmt-spire/|' -e 's|/$|/*|' > zip-excludes.txt

# Create the zip archive, excluding git metadata and all git-ignored paths
zip -r -q rdmt-spire-4-aws.zip rdmt-spire -x "rdmt-spire/.git/*" "rdmt-spire/.github/*" -x@zip-excludes.txt

rm zip-excludes.txt

unzip -q rdmt-spire-4-aws.zip -d rdmt-spire-4-aws

mv rdmt-spire-4-aws/rdmt-spire/alembic.Dockerfile rdmt-spire-4-aws/rdmt-spire/Dockerfile

cd rdmt-spire-4-aws
zip -r -q ../rdmt-spire-4-aws-alembic.zip rdmt-spire
cd ..

# clean up the version.env file so it isn't version controlled
rm rdmt-spire/version.env
rm -r rdmt-spire-4-aws