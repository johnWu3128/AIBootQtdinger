#!/bin/sh
set -eu
# 后端资源位于/api/，使用^~避免被nginx静态资源正则截走。@author wuyc
index=/usr/share/nginx/html/index.html
# 首屏不再显示旧名称与猫形动画。@author wuyc
sed -i 's/QuantDinger/ClearSignal/g;s@./slogo.png@/api/follow-trading/assets/brand-mark.svg@g' "$index"
if ! grep -q 'clearsignal-loading' "$index"; then
    sed -i 's@</head>@<style id="clearsignal-loading">.pixel-cat-container{display:none!important}.first-loading-wrp .loading-wrp{height:100px;background:url(/api/follow-trading/assets/brand-logo.svg) center/260px auto no-repeat}.brand-text{color:#087f8c}</style></head>@' "$index"
fi
if ! grep -q 'follow-trading/assets/nav.js' "$index"; then
    sed -i 's@</body>@<script defer src="/api/follow-trading/assets/nav.js"></script></body>@' "$index"
fi
if ! grep -q '/brand.js' "$index"; then
    sed -i 's@</body>@<script defer src="/brand.js"></script></body>@' "$index"
fi
for conf in /etc/nginx/conf.d/*.conf; do
    sed -i 's@location /api/ {@location ^~ /api/ {@' "$conf"
done
