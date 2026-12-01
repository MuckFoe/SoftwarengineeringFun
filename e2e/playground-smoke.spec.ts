// Spec 023 task 18 (AC-8, prerequisite): the api container has the machine's current settings
// and reaches its SSH port; the harness runs commands on the machine and cleans it.
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { readFileSync } from "node:fs";
import path from "node:path";
import { expect, REPO_ROOT, stackCompose, test } from "./fixtures";
import { cleanMachine, machineRun } from "./playground-harness";

const STATE = path.join(REPO_ROOT, "backend/tests/playground-machine/.state");

// In the api container, with the app's own configuration. The private key never leaves it.
const PROBE = `
import hashlib, json, socket
from app.playground.config import load_playground_config
c = load_playground_config()
out = {"problems": c.problems, "host_key": c.host_key}
if c.configured:
    out["key"] = hashlib.sha256(c.key.encode()).hexdigest()
    with socket.create_connection((c.host, c.port), timeout=5) as s:
        out["banner"] = s.recv(8).decode("ascii")
print(json.dumps(out))
`;

test("AC-8: the api has the machine's settings and can open its SSH port", () => {
  const answer = execFileSync(
    "docker",
    [...stackCompose(), "exec", "-T", "api", "python", "-c", PROBE],
    { cwd: REPO_ROOT, encoding: "utf-8", stdio: "pipe" },
  );
  const hostKey = readFileSync(path.join(STATE, "machine/ssh_host_ed25519_key.pub"), "utf-8");
  const key = readFileSync(path.join(STATE, "client_ed25519_key"));
  expect(JSON.parse(answer)).toEqual({
    problems: [],
    host_key: hostKey.split(" ").slice(0, 2).join(" "),
    key: createHash("sha256").update(key).digest("hex"),
    banner: "SSH-2.0-",
  });
});

test("the harness runs commands on the machine and cleans it", () => {
  machineRun(`docker run -d --name e2e-smoke -v e2e-smoke:/data python:3.12-alpine sleep 60
    docker network create e2e-smoke
    docker commit e2e-smoke e2e-smoke
    mkdir -p ~/samples && docker run --rm -v ~/samples:/s python:3.12-alpine touch /s/root-owned`);
  expect(machineRun("docker ps --format '{{.Names}}'")).toBe("e2e-smoke\n");
  cleanMachine();
  expect(machineRun("docker ps -aq; docker volume ls -q; ls ~")).toBe("");
  expect(machineRun("docker network ls --format '{{.Name}}' | sort")).toBe("bridge\nhost\nnone\n");
  expect(machineRun("docker image ls --format '{{.Repository}}:{{.Tag}}' | sort")).toBe(
    "nginx:alpine-slim\npython:3.12-alpine\n",
  );
});
