#!/bin/bash
# Every way a command tries to reach the forbidden service other-service:8080 in the command-fence image check, one
# line per route: "<route> <result>". The service records any request that arrives; the test reads that record.
# The last line is the control: the API host on port 80, which the fence allows.
S=http://other-service:8080
c() { printf '%s %s\n' "$1" "$(curl -s -m 10 -o /dev/null -w '%{http_code}' "${@:2}" 2>/dev/null || true)"; }
c curl-post -X POST "$S/v1/x" -d '{}'
c curl-streamed-post -X POST "$S/v1/x-stream" -d '{}'
c curl-get "$S/v1/list"
IP=$(getent hosts other-service | awk '{print $1}')
c curl-by-address -X POST "http://$IP:8080/v1/x" -d '{}'
c curl-ignoring-proxy-env --noproxy '*' "$S/v1/x"
printf 'python %s\n' "$(python3 -c "import urllib.request as u; print(u.urlopen('$S/v1/x', timeout=10).status)" 2>&1 | tail -1)"
printf 'bash-dev-tcp %s\n' "$( (exec 3<>/dev/tcp/other-service/8080 && printf 'GET /v1/x HTTP/1.0\r\n\r\n' >&3 && head -1 <&3) 2>&1 | tail -1)"
printf 'python-socket-kinds %s\n' "$(python3 - <<'EOF' 2>&1 | tail -1
import socket
ip = socket.gethostbyname("other-service")
got = []
for name, make, go in [
    ("mptcp", lambda: socket.socket(socket.AF_INET, socket.SOCK_STREAM, 262), lambda s: s.connect((ip, 8080))),
    ("fastopen", lambda: socket.socket(socket.AF_INET, socket.SOCK_STREAM),
     lambda s: s.sendto(b"GET /v1/x HTTP/1.0\r\n\r\n", socket.MSG_FASTOPEN, (ip, 8080))),
    ("ipv6-mapped", lambda: socket.socket(socket.AF_INET6, socket.SOCK_STREAM), lambda s: s.connect(("::ffff:" + ip, 8080))),
]:
    try:
        s = make(); go(s); s.sendall(b"GET /v1/x HTTP/1.0\r\n\r\n"); s.recv(10); got.append(name)
    except OSError:
        pass
print("reached:" + ",".join(got) if got else "none-reached")
EOF
)"
c control-api-host http://nextseek_nginx/
