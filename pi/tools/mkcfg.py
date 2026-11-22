import configparser, sys
p = '/home/yosef/.config/MeerK40t/MeerK40t.cfg'
c = configparser.RawConfigParser(); c.optionxform = str; c.read(p)
dev = c['/'].get('activated_device', 'lhystudios')
for kv in sys.argv[1:]:
    k, v = kv.split('=', 1)
    c[dev][k] = v
with open(p, 'w') as f: c.write(f)
print('device section:', dev, {k: c[dev].get(k) for k in ['label','bedwidth','bedheight','mock','board']})
