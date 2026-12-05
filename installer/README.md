# Debian server bootstrap and model provisioning

The project intentionally does not include large model weights. A supported first deployment is to install Debian Server interactively, enable OpenSSH Server, then inject this project over SSH and run `installer/install-james-assistant.sh`. This avoids destructive unattended disk partitioning and keeps model choice separate from the OS image.

The bootstrap supports Debian + systemd; it copies the project, installs Hub Python requirements, generates API keys for placeholders, configures tmpfs/sysctl/systemd, and starts the Hub in degraded-capable mode. `--with-audio` additionally installs audio Python packages, but no Kokoro or wake-word weights. GPU drivers and `llama-server` are installed/configured for the actual host separately.

See `installer/README.md` for Debian USB installation, SSH transfer, provisioning, model transfer with `scp`, GPU setup, security and troubleshooting.
