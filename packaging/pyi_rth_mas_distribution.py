# PyInstaller runtime hook of the Mac App Store sidecar only (packaging/redevops-sidecar.spec, SIDECAR_FLAVOUR=mas).
# It runs before the entry script and marks the process as the Store distribution (agentic_os/distribution.py): built-in vendor
# endpoints are not used there. Set unconditionally, so the environment the sidecar is started with cannot turn it off.
import os

os.environ["AGENTIC_OS_DISTRIBUTION"] = "mas"
