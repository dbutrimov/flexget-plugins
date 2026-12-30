# flexget-plugins

**flexget-plugins** is the bundle of search/urlrewrite pugins for FlexGet.

---

## LostFilm

Web site: [lostfilm.tv](http://lostfilm.tv)

### Configuration

#### Authorization

```yaml
lostfilm_auth:
  username: 'username_here'
  password: 'password_here'
```

#### UrlRewrite

```yaml
lostfilm:
  regexp: '720p'
```

#### Search

```yaml
lostfilm: yes
```

---

## NewStudio

Web site: [newstudio.tv](http://newstudio.tv)

### Configuration

#### Authorization

```yaml
newstudio_auth:
  username: 'username_here'
  password: 'password_here'
```

---

## BaibaKo

Web site: [baibako.tv](http://baibako.tv)

### Configuration

#### Authorization

```yaml
baibako_auth:
  username: 'username_here'
  password: 'password_here'
```

#### Search

```yaml
baibako: yes
```

```yaml
baibako:
  serial_tab: 'all'  # 'hd720', 'hd1080', 'x264', 'xvid' or 'all' (default)
```

---

## AlexFilm

Web site: [alexfilm.cc](http://alexfilm.org)

### Configuration

#### Authorization

```yaml
alexfilm_auth:
  username: 'username_here'
  password: 'password_here'
```

---

## FlareSolverr

Solves cloudflare challenges for all plugins, which use the session of the task.
Works with [FlareSolverr](https://github.com/FlareSolverr/FlareSolverr) and compatible services,
e.g. [Byparr](https://github.com/ThePhaseless/Byparr).

### Configuration

```yaml
flaresolverr: 'http://localhost:8191/v1'
```

FlexGet and the solver must use the same external IP address: the clearance cookie is bound to it.
If one of them uses IPv6 and another one uses IPv4, the cookie is rejected.

The solver opens the challenged page itself, so it gets the full URL including query parameters (e.g. a passkey).

---

## Tests

The tests log in to real trackers and need a config with credentials. Keep it outside the repository:

```shell
mkdir -p ~/.config/flexget-plugins
cp tests/config.example.yml ~/.config/flexget-plugins/config.yml
chmod 600 ~/.config/flexget-plugins/config.yml
```

Fill in the copy and run the tests:

```shell
python -m unittest tests.test_kinozal
```

Set `FLEXGET_PLUGINS_CONFIG` to use a different path.
