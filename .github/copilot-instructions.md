Read `AGENTS.md` in the repository root before changing anything: it says where to change what, how to test, how to release, and the safety rules.
Note in particular: an edit in `src/` reaches the Docker image and every Kubernetes service, so run all tests (`./si test`).
