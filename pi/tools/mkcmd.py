import socket, sys, time, re
cmds = sys.argv[1:]
s = socket.create_connection(('127.0.0.1', 2323), timeout=5)
s.settimeout(0.5)
out = b''
def drain(t):
    global out
    end = time.time() + t
    while time.time() < end:
        try:
            d = s.recv(65536)
            if not d: break
            out += d
        except socket.timeout:
            pass
drain(0.5)
for c in cmds:
    s.sendall((c + '\n').encode())
    drain(2.5)
s.close()
txt = re.sub(r'\x1b\[[0-9;]*m', '', out.decode(errors='replace'))
print(txt)

