# 第三方素材（vendor）

看板只从这里加载第三方文件。规则：

- 只从官方发布处取：npm registry tarball；下载后先用 npm 元数据里的 `integrity`（sha512）核对 tarball，再原样拷贝文件，不改一个字节。
- 每个目录是 `<名字>-<版本>/`，附上游 LICENSE；每个文件都在 `dashboard/server.py` 的 `ASSETS` 里逐行登记。
- 下表的 sha256 由测试逐个核对（`tests/test_vendor.py`），文件被改动或多出 / 缺少都会失败。
- 升级：换新目录名（新版本号），重新下载、核对、拷贝，更新本表、`ASSETS` 和引用处，删掉旧目录。

## 包

| 目录 | npm 包 | 版本 | 许可证 | tarball | tarball integrity（npm） | tarball sha256 | 取自 tarball 内 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `lucide-1.61.0/` | `lucide` | 1.61.0 | ISC | https://registry.npmjs.org/lucide/-/lucide-1.61.0.tgz | `sha512-RPNMBgej6WjPKuCNEODg83CF8lnraCeDOsZ3HZ7KvUYf0O5hdJBzer/Ax/meBHl3xvrp5NmKX0IDA5myyzlvGw==` | `1fbdd2eef6ce8712f9ea973ef0b12bed93de75581c88ab41166a1085f1cd9150` | package/dist/esm/icons/<名>.mjs、package/LICENSE |
| `inter-5.3.0/` | `@fontsource-variable/inter` | 5.3.0 | OFL-1.1 | https://registry.npmjs.org/@fontsource-variable/inter/-/inter-5.3.0.tgz | `sha512-OupL48va4JNofb97w6NYeF9S7W/kHNKM0Er8Dem5nqi4jeOLrVJDoE8tZEpnMJmtkvNbB1EIPPwHcdkF6b1oUA==` | `d26710dd38e7217484a1d47ee76c024977ec550548876f26d06ed1844af09a14` | package/files/inter-latin-wght-normal.woff2、package/LICENSE |

## 文件

| 文件 | sha256 |
| --- | --- |
| `inter-5.3.0/LICENSE` | `3b0a5fca3d17942cde889069889dedbbbd075e9b599968c82a95f4d944e9b345` |
| `inter-5.3.0/inter-latin-wght-normal.woff2` | `3100e775e8616cd2611beecfa23a4263d7037586789b43f035236a2e6fbd4c62` |
| `lucide-1.61.0/LICENSE` | `b495047bd93a9b06913511076f504daba17d5bbeb3e0650f3bb53a4220329c57` |
| `lucide-1.61.0/icons/activity.mjs` | `e177af2c4fd5ce7086c273a1e49c45a26638c395e6e17266fcb0a7da52a34af9` |
| `lucide-1.61.0/icons/arrow-right.mjs` | `caf98b7e3eac6dbdcad34f697c420b1f6dab8cee56b4d02190ebce05527e4d82` |
| `lucide-1.61.0/icons/bell.mjs` | `adf6e41eb1ca9722c7da87b54a3b2858b4be8c184ecf2b8c00a40992cd2582cd` |
| `lucide-1.61.0/icons/chart-candlestick.mjs` | `b8e74c7ea86448f2be9595e89f301cc2768af56d5e6e1fb81bb238ce69067fe8` |
| `lucide-1.61.0/icons/check.mjs` | `a9040b4089b4243c443360d624b6a9ad336c716410748b3decaad67880520d4a` |
| `lucide-1.61.0/icons/circle-pause.mjs` | `ec123deb6523cdb40e7c07039d612c4e44f543d77ad393a9e121938b3adcb2b0` |
| `lucide-1.61.0/icons/clock.mjs` | `5b1a02a7515e7f411efc3ba46177ba1ad64935266d98dd52d63549b90aad28b9` |
| `lucide-1.61.0/icons/coins.mjs` | `599e3c4556d2adc6fd1a8d6961533119eb098679a64bacb808f5f059672815d1` |
| `lucide-1.61.0/icons/file-text.mjs` | `b9317db06a2c63e1f04e0cfe58a33bb90eb405464d6d306ce15b9e0ecc6b32e2` |
| `lucide-1.61.0/icons/flask-conical.mjs` | `6fc8369e94bade5730cbcda3c6b4365b00be4f4f3409bbf20bebeb97a9bdcff0` |
| `lucide-1.61.0/icons/house.mjs` | `6d6a13aa6e04d72fa2f472790c3d48d9f6f268e598e97d6b1da7698227e5af4e` |
| `lucide-1.61.0/icons/info.mjs` | `f9ffb928babef6ee2bb9b8c3b56adbb20c0fe39c9b1d3632ad7684ad6fbf983a` |
| `lucide-1.61.0/icons/layers.mjs` | `9c4b9ac32c9d165fb32c29a64b32d30b720cb44571c0f0d07467d3376939b5d0` |
| `lucide-1.61.0/icons/list-checks.mjs` | `faae7e30b3a7e58e015d8554df46b94535b8913e82a7f868dfd414311d5c4b3d` |
| `lucide-1.61.0/icons/lock.mjs` | `f4176d6e2654cdc5a9002d321ea8d4ae2618fd2344c25bbb0fcc1f67b3185acc` |
| `lucide-1.61.0/icons/moon.mjs` | `be77c66e9b16a64a6d887838a81c3e7f34200c42127fb7cfd1513066c6390914` |
| `lucide-1.61.0/icons/radar.mjs` | `55ec2b63e95cde0f8496533792ee0644618f94964b1996facf2349eec7173d49` |
| `lucide-1.61.0/icons/refresh-cw.mjs` | `fae1f18666656bdeacb448553e8d444eb40052484592a40eccaaadddd43b1173` |
| `lucide-1.61.0/icons/shield-alert.mjs` | `83cb623d37ab46398137a03f8c8341dc62a608b95f901e53cb32eba99f89fa16` |
| `lucide-1.61.0/icons/sliders-horizontal.mjs` | `0d8f92b728b6fcd16565c43d3c400624b00048a099d31c887087e573676f589a` |
| `lucide-1.61.0/icons/sun-moon.mjs` | `159cceec983c73f583189602b54b5ccd2019a44cfb5fb75a4986916154ae7795` |
| `lucide-1.61.0/icons/sun.mjs` | `560f20a48d03f080b8d4cb0e5aaf9b5b11920cb404f95c56e51213278887e7c8` |
| `lucide-1.61.0/icons/triangle-alert.mjs` | `72710a3756a33f9e3369ead092d49f1e542121a6c97fa64ec6fe7ca19b9ad496` |
| `lucide-1.61.0/icons/trophy.mjs` | `3ea23dbacd183444eec764989cb3aca7bb3fc84b3229d106ad9f829cc0d7d575` |
| `lucide-1.61.0/icons/wallet.mjs` | `0080862d944926667b8122fb3a846a84e1de5dcfb170d4441b839a7d81e73bde` |
