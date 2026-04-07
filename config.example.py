# Copy this to config.py and fill in your sites and apps.

# SITES: plain sites tracked by page hits.
# Key is the domain name (used as the site label in the DB and UI).
# Value is the absolute path to the Apache access log.
SITES = {
    "example.com": "/var/log/apache2/example.com_access.log",
    # "another.example.com": "/var/log/apache2/another.example.com_access.log",
}

# APPS: tracked by distinct active users rather than per-page hits.
# Use a full-domain entry for apps with their own vhost log.
# Use url_prefix for apps living under a path in an existing site's log.
APPS = {
    # Full-domain app:
    # "app.example.com": {
    #     "log":  "/var/log/apache2/app.example.com_access.log",
    #     "site": "app.example.com",
    # },

    # Subpath app (shares example.com's log):
    # "myapp": {
    #     "log":        "/var/log/apache2/example.com_access.log",
    #     "site":       "example.com",
    #     "url_prefix": "/myapp/",
    # },
}
