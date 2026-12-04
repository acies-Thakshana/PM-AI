#!/bin/sh
# AIR RC file: creates .npmrc / .yarnrc pointing at the Carrier CodeArtifact repos.
# Requires AWS credentials exported in the shell (see AIR docs: Getting Started, step 2).
set -e

export AWS_DEFAULT_REGION=us-east-1

# We don't use the login command as-is because it modifies the user's copy of .npmrc.
NPM_LOGIN_DRY_RUN=`aws codeartifact login --tool npm --repository npm-store --domain carrier --domain-owner 652821702517 --dry-run`
NPM_LOGIN_CARRIERIO_DRY_RUN=`aws codeartifact login --tool npm --repository carrier-io --domain carrier --domain-owner 652821702517 --dry-run`
NPM_LOGIN_CARRIER_DRY_RUN=`aws codeartifact login --tool npm --repository carrier --domain carrier --domain-owner 652821702517 --dry-run`

# shellcheck disable=SC2016
TRANSFORM_DRY_RUN_TO_NPMRC='
BEGIN {
print "# generated file; do not edit directly";
}
$4~/registry/ || $5~/true/ || $4~/_authToken$/ {
print $4 "=" $5;
}
'

TRANSFORM_CARRIERIO_DRY_RUN_TO_NPMRC='
BEGIN {
print "# generated file for Carrier-IO; do not edit directly";
}
$4~/registry/ {
print "@carrier-io:" $4 "=" $5;
}
$5~/true/ || $4~/_authToken$/ {
print $4 "=" $5;
}
'

TRANSFORM_CARRIER_DRY_RUN_TO_NPMRC='
BEGIN {
print "# generated file for Carrier-IO; do not edit directly";
}
$4~/registry/ {
print "@carrier:" $4 "=" $5;
}
$5~/true/ || $4~/_authToken$/ {
print $4 "=" $5;
}
'

echo "${NPM_LOGIN_DRY_RUN}" | awk "${TRANSFORM_DRY_RUN_TO_NPMRC}" > .npmrc
echo "${NPM_LOGIN_CARRIERIO_DRY_RUN}" | awk "${TRANSFORM_CARRIERIO_DRY_RUN_TO_NPMRC}" >> .npmrc
echo "${NPM_LOGIN_CARRIER_DRY_RUN}" | awk "${TRANSFORM_CARRIER_DRY_RUN_TO_NPMRC}" >> .npmrc

# shellcheck disable=SC2016
TRANSFORM_DRY_RUN_TO_YARNRC='
BEGIN {
print "# generated file; do not edit directly";
}
$4~/registry/ {
print $4 " \"" $5 "\"";
}
'

TRANSFORM_CARRIERIO_DRY_RUN_TO_YARNRC='
$4~/registry/ {
print "\"" "@carrier-io:" $4 "\" \"" $5 "\"";
}
'

TRANSFORM_CARRIER_DRY_RUN_TO_YARNRC='
$4~/registry/ {
print "\"" "@carrier:" $4 "\" \"" $5 "\"";
}
'

echo "${NPM_LOGIN_DRY_RUN}" | awk "${TRANSFORM_DRY_RUN_TO_YARNRC}" > .yarnrc
echo "${NPM_LOGIN_CARRIERIO_DRY_RUN}" | awk "${TRANSFORM_CARRIERIO_DRY_RUN_TO_YARNRC}" >> .yarnrc
echo "${NPM_LOGIN_CARRIER_DRY_RUN}" | awk "${TRANSFORM_CARRIER_DRY_RUN_TO_YARNRC}" >> .yarnrc
