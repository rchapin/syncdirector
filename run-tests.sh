#!/bin/bash

# This software is released under the Revised BSD License.
# See LICENSE for details
#
# Copyright (c) 2019-2026, Ryan Chapin, https://www.ryanchapin.com
# All rights reserved.

###############################################################################
# Wrapper script for setting up and running syncdirector tests
#
# name:     run-tests.sh
# author:   Ryan Chapin
#
################################################################################

################################################################################
#
#---  FUNCTION  ----------------------------------------------------------------
#          NAME:  export_env_vars
#   DESCRIPTION:  Will export all of the required environmental variables to run
#                 the tests
#    PARAMETERS:  None
#       RETURNS:  void
#-------------------------------------------------------------------------------
function export_env_vars {
  set -e

  local override_env_vars=$1
  if [ "$override_env_vars" != "0" ]
  then
    if [ ! -f "$override_env_vars" ]
    then
      printf "ERROR! OVERRIDE_ENV_VARS_PATH, -e argument, pointed to a non-existent file\n\n" >&2
      usage
      #
      # We don't just exit here, because we may be sourcing this script and it would
      # then close the current terminal without giving the user an opportunity to
      # see the error message.  If we were not passed in a path to a valid file for
      # the required env vars, we just fall through and exit without doing anything
      # else.
      #
    fi
    echo "Sourcing required env vars script $OVERRIDE_ENV_VARS_PATH"
    source $OVERRIDE_ENV_VARS_PATH
  fi

  # ------------------------------------------------------------------------------
  # Sane defaults.  Can be overriden by first specifying the variable you want to
  # change as an environmental variable in the calling shell.

  export SYNCDIRECTORINTTEST_PYTHON=${SYNCDIRECTORINTTEST_PYTHON:-$(which python3.13)}

  # Parent directory for all of the integration test files and directories
  export SYNCDIRECTORINTTEST_PARENT_DIR=${SYNCDIRECTORINTTEST_PARENT_DIR:-/var/tmp/syncdirector-integration-test}
  export SYNCDIRECTORINTTEST_CONFIG_DIR=${SYNCDIRECTORINTTEST_CONFIG_DIR:-$SYNCDIRECTORINTTEST_PARENT_DIR/config}
  export SYNCDIRECTORINTTEST_CONFIG_FILE=${SYNCDIRECTORINTTEST_CONFIG_FILE:-syncdirector.yaml}
  export SYNCDIRECTORINTTEST_LOCK_DIR=${SYNCDIRECTORINTTEST_LOCK_DIR:-$SYNCDIRECTORINTTEST_PARENT_DIR/lock}
  export SYNCDIRECTORINTTEST_BLOCK_DIR=${SYNCDIRECTORINTTEST_BLOCK_DIR:-$SYNCDIRECTORINTTEST_PARENT_DIR/block}
  export SYNCDIRECTORINTTEST_PID_DIR=${SYNCDIRECTORINTTEST_PID_DIR:-$SYNCDIRECTORINTTEST_PARENT_DIR/pid}
  export SYNCDIRECTORINTTEST_TEST_DATA_DIR=${SYNCDIRECTORINTTEST_TEST_DATA_DIR:-$SYNCDIRECTORINTTEST_PARENT_DIR/test_data}
  export SYNCDIRECTORINTTEST_TEST_LOCAL_SYNC_TARGET_DIR=${SYNCDIRECTORINTTEST_TEST_LOCAL_SYNC_TARGET_DIR:-$SYNCDIRECTORINTTEST_PARENT_DIR/test_local_sync_target}
  export SYNCDIRECTORINTTEST_DOCKER_DIR=${SYNCDIRECTORINTTEST_DOCKER_DIR:-$SYNCDIRECTORINTTEST_PARENT_DIR/docker}
  # The containers authorize only this key.
  export SYNCDIRECTORINTTEST_SSH_IDENTITY_FILE=${SYNCDIRECTORINTTEST_SSH_IDENTITY_FILE:-$SYNCDIRECTORINTTEST_DOCKER_DIR/id_ed25519}
  export SYNCDIRECTORINTTEST_SSH_IDENTITY_FILE_PUB=${SYNCDIRECTORINTTEST_SSH_IDENTITY_FILE_PUB:-${SYNCDIRECTORINTTEST_SSH_IDENTITY_FILE}.pub}
  # Keys the containers refuse, for the per-key-type SSH error cases.
  export SYNCDIRECTORINTTEST_SSH_IDENTITY_FILE_RSA=${SYNCDIRECTORINTTEST_SSH_IDENTITY_FILE_RSA:-$SYNCDIRECTORINTTEST_DOCKER_DIR/id_rsa}
  export SYNCDIRECTORINTTEST_SSH_IDENTITY_FILE_ECDSA=${SYNCDIRECTORINTTEST_SSH_IDENTITY_FILE_ECDSA:-$SYNCDIRECTORINTTEST_DOCKER_DIR/id_ecdsa}
  # A passphrase-protected key, for the config tests' encrypted key case.
  export SYNCDIRECTORINTTEST_SSH_IDENTITY_FILE_ENCRYPTED=${SYNCDIRECTORINTTEST_SSH_IDENTITY_FILE_ENCRYPTED:-$SYNCDIRECTORINTTEST_DOCKER_DIR/id_ed25519_encrypted}
  export SYNCDIRECTORINTTEST_VIRTENV_DIR=${SYNCDIRECTORINTTEST_VIRTENV_DIR:-$SYNCDIRECTORINTTEST_PARENT_DIR/virtenv}
  # The containers are reached at their address on this network, on port 22, so that each one is a
  # distinct lock host.
  export SYNCDIRECTORINTTEST_DOCKER_NETWORK_NAME=${SYNCDIRECTORINTTEST_DOCKER_NETWORK_NAME:-syncdirector_inttest}
  # A container to which we will test rsyncing to "remotely".
  export SYNCDIRECTORINTTEST_CONTAINER_TARGET_NAME=${SYNCDIRECTORINTTEST_CONTAINER_TARGET_NAME:-syncdirector_inttest_target}
  # "Remote" containers that we will use to check for "remote" lock files.
  export SYNCDIRECTORINTTEST_CONTAINER_REMOTE_NAME=${SYNCDIRECTORINTTEST_CONTAINER_REMOTE_NAME:-syncdirector_inttest_remote}
  export SYNCDIRECTORINTTEST_CONTAINER_REMOTE2_NAME=${SYNCDIRECTORINTTEST_CONTAINER_REMOTE2_NAME:-syncdirector_inttest_remote2}
  export SYNCDIRECTORINTTEST_IMAGE_NAME=${SYNCDIRECTORINTTEST_IMAGE_NAME:-syncdirector_inttest}

  # It doesn't really matter what this password is. We just need something
  # with which we can ssh/rsync to the container to execute the tests
  export SYNCDIRECTORINTTEST_CONTAINER_ROOT_PASSWD=${SYNCDIRECTORINTTEST_CONTAINER_ROOT_PASSWD:-password123}

  # Stepping through the code in a debugger outlasts the default, and an expired wait raises when
  # nothing has gone wrong.
  local waitfor_timeout_seconds=10
  if [ "$DEV_SETUP" -eq 1 ]
  then
    waitfor_timeout_seconds=1000
  fi
  export SYNCDIRECTORINTTEST_WAITFOR_TIMEOUT_SECONDS=${SYNCDIRECTORINTTEST_WAITFOR_TIMEOUT_SECONDS:-$waitfor_timeout_seconds}
  export SYNCDIRECTORINTTEST_WAITFOR_POLL_INTERVAL=${SYNCDIRECTORINTTEST_WAITFOR_POLL_INTERVAL:-0.5}

  export SYNCDIRECTORINTTEST_METRICS_SCRAPER_TARGET_ADDR=${SYNCDIRECTORINTTEST_METRICS_SCRAPER_TARGET_ADDR:-localhost}
  export SYNCDIRECTORINTTEST_METRICS_SCRAPER_TARGET_PORT=${SYNCDIRECTORINTTEST_METRICS_SCRAPER_TARGET_PORT:-9091}

  export SYNCDIRECTORINTTEST_WHICH_PATH=${SYNCDIRECTORINTTEST_WHICH_PATH:-/usr/bin/which}

  set +e
}

#---  FUNCTION  ----------------------------------------------------------------
#          NAME:  check_dependencies
#   DESCRIPTION:  Exits non-zero naming the first command required to set up and
#                 run the tests that is missing.  Installing them is left to the
#                 person or the CI image, so that setup needs no root access.
#-------------------------------------------------------------------------------
function check_dependencies {
  for cmd in docker flock rsync ssh-keygen
  do
    if ! command -v $cmd > /dev/null
    then
      printf "ERROR! required command %s is not installed\n" "$cmd" >&2
      exit 1
    fi
  done

  if [ -z "$SYNCDIRECTORINTTEST_PYTHON" ]
  then
    printf "ERROR! python3.13 not found; set SYNCDIRECTORINTTEST_PYTHON to its path\n" >&2
    exit 1
  fi
  # ensurepip is missing when the distro's venv package (e.g. python3-venv) is not installed.
  if ! $SYNCDIRECTORINTTEST_PYTHON -c 'import ensurepip, venv' 2> /dev/null
  then
    printf "ERROR! %s cannot create a virtual environment; install its venv package\n" \
      "$SYNCDIRECTORINTTEST_PYTHON" >&2
    exit 1
  fi
}

#---  FUNCTION  ----------------------------------------------------------------
#          NAME:  build_docker_test_image
#   DESCRIPTION:  Builds the docker image which we will use to run the tests.
#-------------------------------------------------------------------------------
function build_docker_test_image {
  local start_dir=$(pwd)

  # Generate the ssh keys. Only the first is added to the docker image when we build it.
  ssh-keygen -q -t ed25519 -N '' -f $SYNCDIRECTORINTTEST_SSH_IDENTITY_FILE <<<y 2>&1 >/dev/null
  ssh-keygen -q -t rsa -N '' -f $SYNCDIRECTORINTTEST_SSH_IDENTITY_FILE_RSA <<<y 2>&1 >/dev/null
  ssh-keygen -q -t ecdsa -N '' -f $SYNCDIRECTORINTTEST_SSH_IDENTITY_FILE_ECDSA <<<y 2>&1 >/dev/null
  ssh-keygen -q -t ed25519 -N 'passphrase123' -f $SYNCDIRECTORINTTEST_SSH_IDENTITY_FILE_ENCRYPTED <<<y 2>&1 >/dev/null

  # Copy the docker file to the "build" dir and build the docker image
  cp syncdirector/integration_tests/docker/Dockerfile $SYNCDIRECTORINTTEST_DOCKER_DIR
  cd $SYNCDIRECTORINTTEST_DOCKER_DIR
  docker build --build-arg root_passwd=$SYNCDIRECTORINTTEST_CONTAINER_ROOT_PASSWD -t $SYNCDIRECTORINTTEST_IMAGE_NAME . --network=host

  cd $start_dir
}

#---  FUNCTION  ----------------------------------------------------------------
#          NAME:  create_virtenv
#   DESCRIPTION:  Create the virtual environment and install the application.
#-------------------------------------------------------------------------------
function create_virtenv {
  local env_type=$1
  local virt_env_dir=$SYNCDIRECTORINTTEST_VIRTENV_DIR

  if [ "$env_type" == "dev" ];
  then
    virt_env_dir=~/.virtualenvs/syncdirector
  fi

  $SYNCDIRECTORINTTEST_PYTHON -mvenv $virt_env_dir
  source $virt_env_dir/bin/activate
  pip install -U setuptools pip
  pip install .
  pip install .[test]

  if [ "$env_type" == "dev" ];
  then
    pip install .[dev]
  fi
}

#---  FUNCTION  ----------------------------------------------------------------
#          NAME:  create_test_env_file
#   DESCRIPTION:  Create the env file required for running tests via VSCode
#-------------------------------------------------------------------------------
function create_test_env_file {
  OUTFILE=.env
  echo > $OUTFILE
  env | grep SYNCDIRECTORINTTEST_ | sort >> $OUTFILE
}

#---  FUNCTION  ----------------------------------------------------------------
#          NAME:  dev_setup
#   DESCRIPTION:  Cleans and creates the required test dirs based on the env
#                 vars already defined and creates a developer virtual env.
#-------------------------------------------------------------------------------
function dev_setup {
  setup "dev"
}

#---  FUNCTION  ----------------------------------------------------------------
#          NAME:  setup
#   DESCRIPTION:  Cleans and creates the required test dirs based on the env
#                 vars already defined.
#-------------------------------------------------------------------------------
function setup {
  local env_type=$1

  check_dependencies

  # First run teardown to remove anything left behind
  teardown

  echo "Setting up test environment"
  # Now create the directory structure needed for the tests.
  dirs=(
    "$SYNCDIRECTORINTTEST_PARENT_DIR"
    "$SYNCDIRECTORINTTEST_CONFIG_DIR"
    "$SYNCDIRECTORINTTEST_DOCKER_DIR"
  )
  for dir in "${dirs[@]}"
  do
    mkdir -p $dir
  done

  # Only VS Code reads the .env file, and a test run's values would undo the dev setup's.
  if [ "$env_type" == "dev" ];
  then
    create_test_env_file
  fi
  build_docker_test_image
  create_virtenv $env_type
  echo "Test environment setup complete"
}

#---  FUNCTION  ----------------------------------------------------------------
#          NAME:  teardown
#   DESCRIPTION:  Cleans up the required test dirs based on the env vars already
#                 defined.
#-------------------------------------------------------------------------------
function teardown {
  echo "Tearing down test environment"
  echo "Deleting test dirs"
  rm -rf $SYNCDIRECTORINTTEST_PARENT_DIR

  # It is possible that there is no container, network or image in existence, but
  # we will stop any container a test left running and delete the network and the
  # image to ensure a clean slate.
  echo "Stopping docker containers and deleting test network and image"
  set +e
  docker stop $SYNCDIRECTORINTTEST_CONTAINER_TARGET_NAME 2> /dev/null
  docker stop $SYNCDIRECTORINTTEST_CONTAINER_REMOTE_NAME 2> /dev/null
  docker stop $SYNCDIRECTORINTTEST_CONTAINER_REMOTE2_NAME 2> /dev/null
  docker network rm $SYNCDIRECTORINTTEST_DOCKER_NETWORK_NAME 2> /dev/null
  docker rmi $SYNCDIRECTORINTTEST_IMAGE_NAME 2> /dev/null
  set -e

  echo "Test environment clean-up complete"
}

#---  FUNCTION  ----------------------------------------------------------------
#          NAME:  run_tests
#   DESCRIPTION:  Runs both the unit and integration tests.
#    PARAMETERS:  None
#       RETURNS:  void
#-------------------------------------------------------------------------------

function run_tests {
  set -e
  source $SYNCDIRECTORINTTEST_VIRTENV_DIR/bin/activate
  export PYTHONTRACEMALLOC=1

  echo "======================================================================="
  echo "Running the unit tests"
  coverage run -m unittest discover -s syncdirector/tests # add -k $test_name

  if [ "$OMIT_INTEGRATION_TESTS" -ne 1 ]
  then
    echo "======================================================================="
    echo "Running the integration tests"
    coverage run --append -m unittest discover -s syncdirector/integration_tests --failfast # add -k $test_name
  fi

  coverage report --omit=syncdirector/integration_tests/*
  coverage html --omit=syncdirector/integration_tests/*
  set +e
}

################################################################################
# USAGE:

function usage {
   cat << EOF
Usage: run-tests.sh [OPTIONS]

Options:

  -e OVERRIDE_ENV_VARS_PATH
     Path to the file that contains the any overriding env vars.

  -i OMIT_INTEGRATION_TESTS
     Ommit running the integration tests and just run the unit tests.

  -l LEAVE
     Do not clean any existing environment previously setup.  By default the
     environment is cleaned and re-installed with each invocation of this
     script.

  -t TEARDOWN
     Teardown the test environment on the configured test host.

  --dev-setup Only run the setup for a dev environment without running the tests.

  --setup-only Only run the setup without running the tests.

  --export-env-vars-only
    Only export the require environmental variables for the test, overriding
    the defaults with those env vars defined in the -e file, but do not run the
    test.  To achieve this goal, you must source this script instead of running
    it as an executable script.

    Example:

    $ source ./run-tests.sh -e /path/to/required-env-vars.sh --export-env-vars-only

    Alternatively, you can omit the -e arg to use the defaults.

  -h HELP
     Outputs this basic usage information.
EOF
}

################################################################################
#
# Here we define variables to store the input from the command line arguments as
# well as define the default values.
#
HELP=0
LEAVE=0
TEARDOWN=0
TEARDOWN_ONLY=0
SETUP_ONLY=0
DEV_SETUP=0
EXPORT_ENV_VARS_ONLY=0
OVERRIDE_ENV_VARS_PATH=0
OMIT_INTEGRATION_TESTS=0

PARSED_OPTIONS=`getopt -o hltie: -l export-env-vars-only,dev-setup,setup-only,teardown-only -- "$@"`

# Check to see if the getopts command failed
if [ $? -ne 0 ];
then
   echo "Failed to parse arguments"
   exit 1
fi

eval set -- "$PARSED_OPTIONS"

# Loop through all of the options with a case statement
while true; do
   case "$1" in
      -h)
         HELP=1
         shift
         ;;

      -e)
         OVERRIDE_ENV_VARS_PATH=$2
         shift 2
         ;;

      -i)
         OMIT_INTEGRATION_TESTS=1
         shift
         ;;

      -l)
         LEAVE=1
         shift
         ;;

      -t)
         TEARDOWN=1
         shift
         ;;

      --export-env-vars-only)
         EXPORT_ENV_VARS_ONLY=1
         shift
         ;;

      --dev-setup)
         DEV_SETUP=1
         shift
         ;;

      --setup-only)
         SETUP_ONLY=1
         shift
         ;;

      --teardown-only)
         TEARDOWN_ONLY=1
         shift
         ;;


      --)
         shift
         break
         ;;
   esac
done

if [ "$HELP" -eq 1 ];
then
   usage
   exit
fi

################################################################################

export_env_vars $OVERRIDE_ENV_VARS_PATH
run_script_dir=$(cd $(dirname $0) && pwd)

if [ "$EXPORT_ENV_VARS_ONLY" -eq 1 ]
then
  #
  # Check to make sure that the user actually sourced this script otherwise we
  # can give them a warning so that they won't be confused when they do not
  # see any of the expected env vars.
  #
  current_dirname=`dirname "$0"`
  if [[ "$current_dirname" != *"/bin"* ]]
  then
    cat << EOF

!!!!! WARNING !!!!!
You are trying to just export the env vars, however, it seems as though you did not source this script, but were attempting to execute it.
EOF
    usage
  fi

else
  #
  # If we are to do more than export env vars, continue processing
  #
  if [ "$TEARDOWN_ONLY" -eq 1 ]
  then
    teardown
    exit
  fi

  if [ "$DEV_SETUP" -eq 1 ]
  then
    setup "dev"
    exit
  fi

  if [ "$SETUP_ONLY" -eq 1 ]
  then
    setup "test"
    exit
  fi

  if [ "$LEAVE" -eq 0 ]
  then
    # We are to run setup which will clean any existing test environment
    setup
  fi

  time run_tests

  if [ "$TEARDOWN" -eq 1 ]
  then
    #
    # We should teardown the test setup environment
    #
    teardown
  fi
fi

