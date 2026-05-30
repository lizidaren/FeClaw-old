import sys; sys.path.insert(0, '.')
from config import settings
from qcloud_cos import CosConfig, CosS3Client
import json

config = CosConfig(Region=settings.TENCENT_COS_REGION,
                    SecretId=settings.TENCENT_COS_SECRET_ID,
                    SecretKey=settings.TENCENT_COS_SECRET_KEY)
cli = CosS3Client(config)
COS_PREFIX = settings.TENCENT_COS_PREFIX or 'feclaw/'

# Check gaokao dir
r = cli.list_objects(Bucket=settings.TENCENT_COS_BUCKET, Prefix=COS_PREFIX + 'public/kb/gaokao/', MaxKeys=5)
contents = r.get('Contents', [])
print('gaokao 目录有 {} 个文件'.format(len(contents)))
for c in contents[:3]:
    print('  ' + c['Key'][-80:])

# Check textbooks dir
r = cli.list_objects(Bucket=settings.TENCENT_COS_BUCKET, Prefix=COS_PREFIX + 'public/kb/textbooks/', Delimiter='/', MaxKeys=20)
prefixes = r.get('CommonPrefixes', [])
if prefixes:
    subs = [p['Prefix'].split('/')[-2] for p in prefixes[:10]]
    print('textbooks 子目录: {}'.format(json.dumps(subs)))
else:
    contents = r.get('Contents', [])
    print('textbooks 无子目录, {} 文件'.format(len(contents)))

# Check if gaokao-bench files exist under textbooks
r2 = cli.list_objects(Bucket=settings.TENCENT_COS_BUCKET, Prefix=COS_PREFIX + 'public/kb/textbooks/', MaxKeys=3)
if 'Contents' in r2:
    print('\n示例 textbook file keys:')
    for c in r2['Contents'][:2]:
        print('  ' + c['Key'])