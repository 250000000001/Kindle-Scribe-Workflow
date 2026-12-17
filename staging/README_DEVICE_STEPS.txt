USB-C uses MTP (Portable Device, no drive letter). Check manually.
1. Open This PC -> Kindle Scribe -> Internal Storage.
2. Check the root for update*.bin*. Delete any update*.bin or update.bin.tmp.partial file there if present.
3. Copy WIFI_NO_NET_PROBE into the root of Internal Storage. Verify 0 bytes and no extension.
4. Later, after local SSH package setup, put dropbear-ssh.sh from https://github.com/akshaylahudkar/dropbear-ssh into Internal Storage\documents\.
