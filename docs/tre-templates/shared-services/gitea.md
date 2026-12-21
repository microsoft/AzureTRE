# Gitea Shared Service

As outbound access to public git repositories such as GitHub is often blocked a git mirror may be required. Gitea can be deployed as a shared service to offer this functionality.

Documentation on Gitea can be found here: [https://docs.gitea.io/](https://docs.gitea.io/).

## Deploy

To deploy this shared service you should use the UI (or the API) to issue a request. If you don't see the option available for this specific template make sure it has been built, published and registered by the TRE Admin.

## Getting Started

Connect to the Gitea admin console `https://yourtreuri/gitea/` with the `giteaadmin` user. You can find the password in keyvault as `gitea password`.

## Configuring repositories

By default, this Gitea instance does not have any repositories configured. You can add repositories to Gitea either by using the command line or by using the Gitea web interface.

### Command Line

Make sure you run the following commands using git bash and set your current directory as C:/AzureTRE.

1. On the jumbox, run:
```./templates/workspace_services/gitea/gitea_migrate_repo.sh -t <tre_id> -g <URL_of_github_repo_to_migrate>```
1. If you have issues with token or token doesn't work, you can reset the token by setting it's value to null in Key Vault:
```az keyvault secret set --name gitea-<tre-id>-admin-token --vault-name kv-<tre-id> --value null```

### Gitea Web Interface

1. on the jumbox, open Edge and go to:
```https://gitea-<TRE_ID>.azurewebsites.net/```
1. Authenticate yourself using username ```giteaadmin``` and the secret ```<gitea-TRE_ID-administrator-password>``` stored in the keyvault,
1. Add the repository of your choice

### Verify can access the mirrored repository

From a virtual machine within a workspace:
- Command line: ```git clone https://gitea-<TRE_ID>.azurewebsites.net/giteaadmin/<NameOfrepository>```
- Gitea Web Interface: ```https://gitea-<TRE_ID>.azurewebsites.net/```

## Network requirements

Gitea needs to be able to access the following resource outside the Azure TRE VNET via explicitly allowed [Service Tags](https://docs.microsoft.com/en-us/azure/virtual-network/service-tags-overview) or URLs.

| Service Tag / Destination | Justification |
| --- | --- |
| AzureActiveDirectory | Authorize the signed in user against Microsoft Entra ID. |
| AzureContainerRegistry | Pull the Gitea container image, as it is located in Azure Container Registry. |
| `(www.)github.com` | Allows Gitea to mirror any repo on GitHub |

## Upgrading to version 1.0.0

Migrating existing Gitea services to the major version 1.0.0 is not currently supported. This is due to the breaking change in the Terraform to migrate from the deprecated mysql_server to the new mysql_flexible_server.

## Upgrading to version 1.2.6

Before version 1.2.6, the Gitea shared service wrote secrets to the console log of its web app. The web app sends this log to the Log Analytics workspace of the TRE core, so all people who can read it can read these secrets:

- An access token of the `giteaadmin` user, with the name `gitea-admin`. Gitea printed it at the first start.
- The password of the `giteaadmin` user. Gitea printed it at each later start, because the user create failed.

If a Gitea shared service ran an earlier version, do these steps after the upgrade:

1. Sign in to Gitea as `giteaadmin`. In the user settings, open Applications and delete the access token `gitea-admin`. Keep the token with the name `giteaadmin`, because `gitea_migrate_repo.sh` uses it.
2. If the people who can read Log Analytics must not get admin access to Gitea, change the password of `giteaadmin` in Gitea. Keep the new password in a safe location. The Key Vault secret `gitea-<TRE_ID>-administrator-password` keeps the old value, because the start script does not change the password of an existing admin user.
3. If you changed the password, `gitea_migrate_repo.sh` cannot make a new access token, because it signs in with the old password from the Key Vault:
    - Do not set the Key Vault secret `gitea-<TRE_ID>-admin-token` to `null`.
    - Do not write the new password to `gitea-<TRE_ID>-administrator-password`. The next update of the service writes the old value back.
    - To replace the token, make it with the new password on the jumpbox, and store the returned token in Key Vault only if the request succeeds. `curl` asks for the password:

    ```bash
    curl --fail --show-error -X POST -H "Content-Type: application/json" -u giteaadmin \
      -d '{"name": "giteaadmin-<date>", "scopes": ["write:repository"]}' \
      https://gitea-<TRE_ID>.azurewebsites.net/api/v1/users/giteaadmin/tokens
    az keyvault secret set --name gitea-<TRE_ID>-admin-token --vault-name kv-<TRE_ID> --value <sha1 value from the response>
    ```

## Upgrading to version 2.0.0

This release upgrades Gitea to 28.4.0 and disables Gitea Actions by default. Plan a maintenance window.

1. Stop the Gitea web app so it cannot write to MySQL or the file share during backup.
2. While the app is stopped, back up MySQL and the entire `gitea-data` file share, including configuration, repositories, and Git LFS objects. Keep both backups as a set for rollback.
3. Use a [force version update](../../tre-admins/upgrading-resources.md#force-version-update) to upgrade the service, then start the web app if it remains stopped.

Gitea migrates the database on startup. To roll back after migration, stop the web app and restore both pre-upgrade backups before starting the old image.

### Convert the MySQL collation

For upgrades from the legacy `utf8` database, complete the conversion before reopening the service for writes. Terraform preserves existing database settings during the upgrade. Fresh installs already use `utf8mb4` with `utf8mb4_bin`. If the database was converted previously, verify that its default and text columns already use `utf8mb4_bin` before skipping the conversion.

Keep user and automation writes paused. Let the upgraded web app finish its startup migration, then stop it before converting the database.

#### Run the conversion from a VM

Use an authorized VM with Docker, access to the deployed image in the container registry, and private DNS and network access to the service's MySQL server. Use the full deployed Gitea 28.4.0 image reference and the database host, name, and user from the web app settings. Enter the database password from its referenced Key Vault secret at the hidden prompt.

The one-off container uses a temporary configuration and verifies MySQL TLS. Run this only on a trusted VM because Docker administrators on that host can read container environment variables.

```bash
(
  set -e
  export GITEA__database__DB_TYPE=mysql
  export GITEA__database__HOST='<mysql-fqdn>:3306'
  export GITEA__database__NAME='<database-name>'
  export GITEA__database__USER='<database-user>'
  export GITEA__database__SSL_MODE=true
  export GITEA__database__CHARSET_COLLATION=utf8mb4_bin
  export GITEA__database__LOG_SQL=false
  export GITEA__database__SLOW_QUERY_THRESHOLD=0s
  export GITEA__security__INSTALL_LOCK=true
  read -r -s -p 'MySQL password: ' GITEA__database__PASSWD
  printf '\n'
  export GITEA__database__PASSWD

  docker run --rm --entrypoint /bin/sh \
    --env GITEA__database__DB_TYPE --env GITEA__database__HOST \
    --env GITEA__database__NAME --env GITEA__database__USER --env GITEA__database__PASSWD \
    --env GITEA__database__SSL_MODE --env GITEA__database__CHARSET_COLLATION \
    --env GITEA__database__LOG_SQL --env GITEA__database__SLOW_QUERY_THRESHOLD \
    --env GITEA__security__INSTALL_LOCK '<deployed-gitea-image>' -ec '
      umask 077
      install -d -m 0700 -o git -g git /data/gitea /data/gitea/conf
      su-exec git environment-to-ini --config /data/gitea/conf/app.ini
      exec su-exec git gitea --config /data/gitea/conf/app.ini doctor convert
    '
)
```

After conversion, start the web app and sign in as an administrator. In **Site Administration → Dashboard**, run **Sync missed branches from git data to databases**. Verify branch listing in the UI or API before resuming writes.

### Replace an existing unrestricted migration token

Create an access token with the `write:repository` scope using the [token creation command above](#upgrading-to-version-126). Give it a new name and update the `gitea-<TRE_ID>-admin-token` Key Vault secret with its value. Verify the migration helper can use the replacement, then revoke the old token in Gitea.
