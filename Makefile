CLOUD := software/cloud

.PHONY: backend dashboard setup

backend:
	cd $(CLOUD) && .venv/bin/moose dev

dashboard:
	cd $(CLOUD) && .venv/bin/python dashboard/dashboard_app.py

setup:
	python -m venv $(CLOUD)/.venv
	$(CLOUD)/.venv/bin/pip install -r $(CLOUD)/requirements.txt -r $(CLOUD)/dashboard/requirements.txt
