# Fretly on the home network

Flux manages the player and CPU worker deployments, their shared SSD claim, Service, ingress policies and HTTPS route. The route uses the existing wildcard certificate on Traefik’s websecure entry point. The gateway may mask the client IP. Fretly also requires device pairing and restricts subscription administration to the loopback connection.

This deployment adopts an existing private installation. Its fretly-web and fretly-audio ConfigMaps, prepared Python environment and model on the claim, and fretly-connection Secret are private prerequisites outside this public repository. Restore those before reconciling on a fresh cluster. The Python image digest pins the runtime base. Keep release asset keys and the build annotation in player.yaml aligned with the private web bundle. Never commit generated pairing pages, media, tokens or application code here.

The namespace and library claim are protected from Flux pruning. Keep one replica of each workload and the Recreate strategy for the single-node SQLite queue. Removing this application from the inventory does not erase the library.
