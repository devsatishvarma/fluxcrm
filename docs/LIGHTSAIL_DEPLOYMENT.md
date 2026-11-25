# Deploy GlideCRM on Amazon Lightsail

This guide deploys GlideCRM as a single-server production installation on an
Ubuntu Lightsail instance. It uses Docker Compose for the application,
MySQL, and scheduler, with Caddy providing HTTPS and serving static and
uploaded files.

## Capacity and cost guardrail

For a small initial deployment, use one Linux/Unix Lightsail instance with
**2 GB RAM / 60 GB SSD** (the USD $12 monthly bundle when this guide was
written). This is the smallest recommended plan for the combined MySQL and
Django containers; do not use the 1 GB plan for production.

To keep AWS charges below USD $25 per month before taxes:

- Use exactly one instance. Do not add a Lightsail load balancer or managed
  database.
- Attach one static IPv4 address to the instance. It is free while attached.
- Retain only a small number of snapshots; snapshot storage is billed
  separately.
- Create AWS Budget alerts at $15, $18, and $20. Budget alerts are warnings,
  not instantaneous spending limits.

AWS prices and bundle details can change. Verify the current price in the
[Lightsail pricing page](https://aws.amazon.com/lightsail/pricing/) before
creating resources.

## Prerequisites

1. A running Ubuntu 24.04 Lightsail instance with the 2 GB plan.
2. A static IPv4 address attached to that instance.
3. A domain name that you control. This deployment uses
   `glidecrm.infosharesystems.io` as an example; replace it with the actual
   hostname if different.
4. Lightsail firewall rules allowing inbound TCP ports 80 and 443. Restrict
   SSH (TCP 22) to trusted IP addresses where possible. Do not expose 3306 or
   8000.
5. An A record for the hostname pointing at the Lightsail static IPv4 address.
   Confirm it has propagated before requesting a certificate:

   ```bash
   getent hosts glidecrm.infosharesystems.io
   ```

## Prepare the server

Connect over SSH and install Docker Compose and Git:

```bash
sudo apt-get update
sudo apt-get install -y git docker.io docker-compose-v2
sudo systemctl enable --now docker
sudo usermod -aG docker ubuntu
```

Disconnect and reconnect so the Docker group membership applies. Then clone
the repository and create the persistent volumes:

```bash
git clone https://github.com/devsatishvarma/fluxcrm.git
cd fluxcrm
docker volume create fluxcrm_mysql_data
docker volume create fluxcrm_uploads
cp .env.example .env
```

Optional but recommended for the 2 GB plan: create a 1 GB swap file to protect
against temporary memory spikes while Docker builds the image.

```bash
sudo fallocate -l 1G /swapfile
sudo chmod 600 /swapfile
sudo mkswap /swapfile
sudo swapon /swapfile
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
free -h
```

## Configure production secrets

Generate one Django secret and two database passwords. Do not commit or share
these values.

```bash
openssl rand -hex 48  # DJANGO_SECRET_KEY
openssl rand -hex 32  # MYSQL_PASSWORD
openssl rand -hex 32  # MYSQL_ROOT_PASSWORD
```

Edit `.env` and use the generated values:

```dotenv
DJANGO_DEBUG=false
DJANGO_SECRET_KEY=<output of openssl rand -hex 48>
DJANGO_ALLOWED_HOSTS=glidecrm.infosharesystems.io,localhost,127.0.0.1
DJANGO_CSRF_TRUSTED_ORIGINS=https://glidecrm.infosharesystems.io

DJANGO_SECURE_COOKIES=true
DJANGO_SECURE_SSL_REDIRECT=true
DJANGO_SECURE_HSTS_SECONDS=0
DJANGO_SECURE_HSTS_PRELOAD=false
DJANGO_SECURE_REFERRER_POLICY=same-origin
DJANGO_TRUST_PROXY_HEADERS=true
DJANGO_LOG_LEVEL=INFO

MYSQL_DATABASE=glidecrm
MYSQL_USER=glidecrm
MYSQL_PASSWORD=<output of first openssl rand -hex 32>
MYSQL_ROOT_PASSWORD=<output of second openssl rand -hex 32>
MYSQL_HOST=database
MYSQL_PORT=3306
MYSQL_CONN_MAX_AGE=60

MYSQL_EXPOSE_PORT=3306
WEB_PORT=8000
```

`localhost` and `127.0.0.1` are intentionally included in
`DJANGO_ALLOWED_HOSTS`: the Compose health check uses that hostname inside the
web container.

## Add Caddy and the production Compose override

Create `Caddyfile` in the repository root. Replace the email address if
needed.

```caddy
{
    email admin@infosharesystems.io
}

glidecrm.infosharesystems.io {
    encode zstd gzip

    handle_path /static/* {
        root * /srv/static
        file_server
    }

    handle_path /media/* {
        root * /srv/uploads
        file_server
    }

    handle {
        reverse_proxy web:8000
    }
}
```

Create `compose.production.yaml` in the repository root:

```yaml
services:
  web:
    command:
      - sh
      - -c
      - >
        python manage.py migrate --noinput &&
        python manage.py collectstatic --noinput &&
        gunicorn glidecrm.wsgi:application
        --bind 0.0.0.0:8000
        --access-logfile -
        --error-logfile -

  caddy:
    image: caddy:2-alpine
    restart: unless-stopped
    depends_on:
      web:
        condition: service_healthy
    ports:
      - "80:80"
      - "443:443"
    volumes:
      - ./Caddyfile:/etc/caddy/Caddyfile:ro
      - staticfiles:/srv/static:ro
      - uploads:/srv/uploads:ro
      - caddy_data:/data
      - caddy_config:/config

volumes:
  caddy_data:
  caddy_config:
```

The override runs `collectstatic` after the named static-files volume is
mounted. Caddy can then serve both static files and user uploads. It also
obtains and renews the HTTPS certificate automatically.

## Launch and verify

Validate the merged configuration, then build and start the stack:

```bash
docker compose -f compose.yaml -f compose.production.yaml config --quiet
docker compose -f compose.yaml -f compose.production.yaml up -d --build
docker compose -f compose.yaml -f compose.production.yaml ps
```

Four services should be running: `database`, `web`, `scheduler`, and `caddy`.

Verify database readiness locally and then verify the public HTTPS endpoint:

```bash
curl -f http://127.0.0.1:8000/ready/
curl -f https://glidecrm.infosharesystems.io/ready/
```

On a new installation with an empty database, create the first application
administrator:

```bash
docker compose -f compose.yaml -f compose.production.yaml exec web \
  python manage.py createsuperuser
```

Open `https://glidecrm.infosharesystems.io/` and confirm that login, static
assets, and uploads work.

## Use an existing CRM database

If the CRM data and administrator already exist, do **not** complete the setup
screen or create another administrator. Point the web and scheduler containers
at the existing database by changing these `.env` values:

```dotenv
MYSQL_HOST=<existing-mysql-host-or-private-ip>
MYSQL_PORT=3306
MYSQL_DATABASE=<existing-database-name>
MYSQL_USER=<existing-database-user>
MYSQL_PASSWORD=<existing-database-password>
```

The `MYSQL_HOST` value is no longer overridden by Compose. Recreate the app
containers and verify that the configured database contains the existing users:

```bash
docker compose -f compose.yaml -f compose.production.yaml up -d --force-recreate web scheduler
docker compose -f compose.yaml -f compose.production.yaml exec web python manage.py migrate --noinput
docker compose -f compose.yaml -f compose.production.yaml exec web python manage.py shell -c \
  "from identity.models import User, CompanySettings; print('users', User.objects.count()); print('company', CompanySettings.objects.count()); print(list(User.objects.values_list('username', flat=True)[:10]))"
```

When the user count is greater than zero, `/` redirects to `/login/`; the setup
screen is shown only for an empty installation. The local `database` service
may remain running, but it is not used while `MYSQL_HOST` points elsewhere.

## Routine operations

### View status and logs

```bash
docker compose -f compose.yaml -f compose.production.yaml ps
docker compose -f compose.yaml -f compose.production.yaml logs --tail=100 web
docker compose -f compose.yaml -f compose.production.yaml logs --tail=100 caddy
```

### Deploy an update

Back up before updating. Then pull the target revision, rebuild, and check
readiness:

```bash
BACKUP_PASSPHRASE='<long backup secret>' ./scripts/backup_database.sh
git pull
docker compose -f compose.yaml -f compose.production.yaml up -d --build
curl -f https://glidecrm.infosharesystems.io/ready/
```

### Backups and restore

The backup script creates a consistent MySQL dump plus uploads archive under
the ignored `backups/` directory. Set a passphrase and copy encrypted backups
off the server. A backup retained only on the same instance is not an
off-host backup.

```bash
BACKUP_PASSPHRASE='<long backup secret>' ./scripts/backup_database.sh
```

See [OPERATIONS.md](OPERATIONS.md) for restore drills and release rollback.

## Post-launch hardening

After HTTPS has been verified for several days, enable HSTS by setting:

```dotenv
DJANGO_SECURE_HSTS_SECONDS=31536000
```

Restart the stack after changing it:

```bash
docker compose -f compose.yaml -f compose.production.yaml up -d
```

Configure a real SMTP provider before relying on password-reset email. The
current application defaults to the console email backend, which is suitable
for development but does not send email to users.
