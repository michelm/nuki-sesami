set shell := ["bash", "-euo", "pipefail", "-c"]

default:
    @just --list

# Run formatting, lint, type checks, unit tests, and wheel build/verification
check:
    ./build.sh

# Run unit tests with branch coverage report
cov:
    hatch run cov

# Run protocol contract test against shared contract fixture
test-contracts:
    hatch run test tests/test_protocol_contract.py

# Run live Docker/Podman Mosquitto + mock-GPIO + Web UI integration tests
test-integration:
    ./tests/integration/run_integration.sh

# Launch local Mosquitto + mock-GPIO nuki-sesami + nuki-sesami-web for browser preview
preview-web:
    ./tests/integration/run_preview.sh

# Run Debian Bookworm & Trixie systemd deployment and upgrade tests
test-deploy:
    ./tests/deploy/run_deploy_tests.sh
