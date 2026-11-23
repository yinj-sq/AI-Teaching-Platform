"""只解析部署配置；nginx -t 使用临时前缀、测试证书和替换后的容器主机名，不启停服务。"""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
import subprocess
import tempfile


def main():
    import yaml
    root = Path(__file__).resolve().parents[2]
    for name in ('docker-compose.yml', 'docker-compose.https.yml'):
        config = yaml.safe_load((root / name).read_text(encoding='utf-8'))
        assert isinstance(config['services'], dict)
        print('[PASS] YAML parse:', name)
    nginx = Path('C:/nginx/nginx.exe')
    if not nginx.exists():
        print('[SKIP] nginx -t: C:/nginx/nginx.exe not available')
        return
    from cryptography import x509
    from cryptography.x509.oid import NameOID
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    temp = Path(tempfile.mkdtemp(prefix='aitp-nginx-check-', dir='C:/'))
    (temp / 'logs').mkdir()
    (temp / 'temp').mkdir()
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, 'localhost')])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(days=1)).sign(key, hashes.SHA256()))
    certpath, keypath = temp / 'cert.pem', temp / 'key.pem'
    certpath.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    keypath.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                        serialization.NoEncryption()))
    for name in ('nginx.conf', 'nginx.https.conf', 'docs/AI-Teaching-Platform-nossl.conf', 'docs/AI-Teaching-Platform-ssl.conf'):
        text = (root / name).read_text(encoding='utf-8')
        text = text.replace('server backend:8000;', 'server 127.0.0.1:8000;')
        text = re.sub(r'(?m)^(\s*ssl_certificate\s+)[^;]+;', lambda m: m[1] + '"' + certpath.as_posix() + '";', text)
        text = re.sub(r'(?m)^(\s*ssl_certificate_key\s+)[^;]+;', lambda m: m[1] + '"' + keypath.as_posix() + '";', text)
        text = re.sub(r'(?m)^(\s*access_log\s+)[^;]+;', lambda m: m[1] + '"' + (temp / 'logs/access.log').as_posix() + '" safe;', text)
        site = temp / 'site.conf'
        site.write_text(text, encoding='utf-8')
        wrapper = temp / 'test.conf'
        wrapper.write_text('events {}\nhttp { include C:/nginx/conf/mime.types; include "' + site.as_posix() + '"; }\n', encoding='utf-8')
        r = subprocess.run([str(nginx), '-t', '-p', temp.as_posix() + '/', '-c', wrapper.as_posix()], capture_output=True)
        print('[PASS]' if r.returncode == 0 else '[FAIL]', name)
        if r.returncode:
            raise RuntimeError(r.stderr.decode('utf-8', 'replace'))
    print('Nginx syntax: 4/4; container execution not tested')


if __name__ == '__main__':
    main()
