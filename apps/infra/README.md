# infra — deployment as a governed mission (Terraform + Ansible)

The `infra` operator turns a deploy into a Mission Runtime mission (`deploy_app` template):

    edge-sentinel.supply_chain_scan → infra.plan → [approval] infra.provision → infra.configure → infra.verify

- **infra.plan / provision / destroy_delta** → `terraform -chdir=deploy/terraform/envs/<cloud> plan|apply|destroy`
  (clouds: `aws`, `gcp`, `azure`, `digitalocean`). `provision` is approval-gated; `destroy_delta` is its saga undo.
- **infra.configure / rollback_release** → `ansible-playbook deploy/ansible/playbooks/{deploy-app,rollback}.yml`.
- **infra.verify** → `/health` + `/capabilities` smoke against the deployed host.

Credentials never live in HCL. terraform and ansible receive only the ones named in
`AGENTIC_OS_INFRA_CREDENTIALS` (`NAME=reference` pairs read from the secret store at each launch, for example
`AWS_ACCESS_KEY_ID=keepassxc:Redevops/aws-id AWS_SECRET_ACCESS_KEY=keepassxc:Redevops/aws-key`,
`TF_VAR_do_token=file:cloud/do`, `ARM_CLIENT_SECRET=vault:cloud/azure`), plus their non-secret settings (region, profile,
project). GCP application-default credentials and `~/.aws/credentials` are files the tools still read themselves; set
`AGENTIC_OS_INFRA_CREDENTIALS=none` when nothing needs to be passed. A reference that cannot be read, or a credential
left in the environment unnamed, stops the command with an error naming the setting (docs/SECRETS.md, "Credentials of
the infra, sky and compliance operators"). `INFRA_DEPLOY_ROOT` overrides the deploy-tree location.

## Authorization note

Note: basic permissions authorise the app INSTANCE, not callers: an instance with write grants lets every caller who can reach it write. See `docs/PERMISSIONS_MIGRATION.md` section 29.
