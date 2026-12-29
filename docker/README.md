# Running the SIL in a container

`./sil` uses three services built from the same Docker image. All mount the
checkout read-only at `/work`.

- `check` runs unit tests and catalog checks as an unprivileged user with no
  network, no capabilities and a writable temporary directory.
- `builder` writes to `./build`. Only OpenWrt builds mount the host Docker
  socket. This grants control of the Docker daemon, so use trusted sources.
- `sil` runs QEMU, system tests and interactive shells. It needs privileges
  for network namespaces, taps and CPU control. It writes to `./build/runs`
  and runs without the Docker socket.

Works on a Linux host with Docker, and on Windows through WSL2: clone into the
WSL distro's own filesystem (for example `~/Shield-SIL`, not `/mnt/c` or `/mnt/d`,
which is far slower for 32 GB sparse disk images) and use Docker inside that distro
(native Docker Engine, or Docker Desktop with WSL integration).

```sh
./sil all                      # unit tests, build openwrt-24.10.3, boot it, system tests
./sil test ubuntu-26.04        # builds the image if missing or stale
./sil test openwrt-24.10.3 -k network   # extra args go to pytest
./sil up                       # boot and keep running; Ctrl-C stops
./sil ssh                      # in a second terminal: root shell on the Shield (OpenWrt)
./sil ssh ubus call shield status   # or one command there
./sil lan                      # in a second terminal: shell on the LAN client (192.168.100.50)
./sil lan curl -s http://192.168.100.1/   # or one command there
./sil images                   # catalog, and what's built
./sil shell                    # a root shell in the SIL container
```

From Windows PowerShell, prefix any of these with
`wsl -d Ubuntu --cd /home/<you>/Shield-SIL --`, for example
`wsl -d Ubuntu --cd /home/<you>/Shield-SIL -- ./sil all`.

Notes

- Every command streams build, boot and pytest output to the terminal (`pytest -v`).
- Each `./sil` command runs in its own container with its own network namespace,
  so `./sil test` can run while `./sil up` keeps a Shield running.
- The OpenWrt builder pulls `openwrt/*` images through the host's Docker socket
  and runs the ImageBuilder and SDK containers using that daemon.
- Disk: the images are sparse, but plan on about 30 GB with every image built.
