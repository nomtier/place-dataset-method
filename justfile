set shell := ["bash", "-euo", "pipefail", "-c"]

default:
    @just --list

check:
    PYTHONPATH=src python3 -m unittest discover -s tests -v
    PYTHONPATH=src python3 -m compileall -q src tests

check-adapters:
    PYTHONPATH=src .venv/bin/python -m unittest discover -s tests -v
    PYTHONPATH=src .venv/bin/python -m compileall -q src tests

# Show the current or most recent method command without controlling it.
monitor:
    PYTHONPATH=src .venv/bin/python -m place_dataset_method.cli monitor

example:
    rm -rf build/example
    rm -rf build/example-config
    PYTHONPATH=src python3 -m place_dataset_method.cli prepare-ledgers \
      --overture examples/overture.jsonl \
      --osm examples/osm.jsonl \
      --config config \
      --output build/example-config
    PYTHONPATH=src python3 -m place_dataset_method.cli build \
      --overture examples/overture.jsonl \
      --osm examples/osm.jsonl \
      --config build/example-config \
      --release-spec examples/release-spec.json \
      --evidence examples/evidence \
      --fixture \
      --output build/example

verify-example: example
    PYTHONPATH=src python3 -m place_dataset_method.cli verify \
      --release build/example

method-package-example:
    rm -rf build/example-method-package
    PYTHONPATH=src python3 -m place_dataset_method.cli package-method \
      --overture examples/overture.jsonl \
      --osm examples/osm.jsonl \
      --config config \
      --release-spec examples/release-spec.json \
      --evidence examples/evidence \
      --method-root . \
      --fixture \
      --output build/example-method-package

verify-method-package-example: method-package-example
    PYTHONPATH=src python3 -m place_dataset_method.cli verify-method-package \
      --package build/example-method-package

package VERSION:
    mkdir -p dist
    git archive --format=tar.gz \
      --prefix=place-dataset-method-{{VERSION}}/ \
      -o dist/place-dataset-method-{{VERSION}}.tar.gz HEAD
