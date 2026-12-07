#!/bin/sh
set -eu
# 后端资源位于/api/，使用^~避免被nginx静态资源正则截走。@author wuyc
index=/usr/share/nginx/html/index.html
if ! grep -q 'follow-trading/assets/nav.js' "$index"; then
    sed -i 's@</body>@<script defer src="/api/follow-trading/assets/nav.js"></script></body>@' "$index"
fi
for conf in /etc/nginx/conf.d/*.conf; do
    sed -i 's@location /api/ {@location ^~ /api/ {@' "$conf"
done
