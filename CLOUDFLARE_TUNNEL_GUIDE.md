# คู่มือเสริม: พ่วง Cloudflare Tunnel (`cloudflared`) เพื่อเปิดดูจากนอก รพ. / มือถือ

หากต้องการเปิดดูหน้าเว็บ **SOC Vision AI Local Edition (`http://localhost:8088`)** จากมือถือหรือนอกวง LAN โรงพยาบาล โดยไม่ต้องเปิด Port Forwarding ที่ Router สามารถใช้ **Cloudflare Tunnel (ฟรี)** ได้ดังนี้:

> **สำคัญก่อนเปิดออกเน็ต:** กรุณาตั้ง **รหัส PIN** ในหน้า `⚙️ ตั้งค่า NVR6` บนหน้าเว็บ `http://localhost:8088` ก่อนทุกครั้ง

---

## วิธีที่ 1: เปิดลิงก์ชั่วคราวทันที (Quick Tunnel — ไม่ต้องมีโดเมน)

1. ติดตั้ง `cloudflared` บนเครื่องกล้อง (เปิด PowerShell / CMD):
   ```powershell
   winget install --id Cloudflare.cloudflared
   ```
2. รันคำสั่งเชื่อมเข้าพอร์ต `8088`:
   ```powershell
   cloudflared tunnel --url http://localhost:8088
   ```
3. จะได้ลิงก์ HTTPS ชั่วคราวเช่น `https://xxxx-xxxx.trycloudflare.com` เปิดจากมือถือได้ทันที (ปิดหน้าต่าง CMD เพื่อหยุด)

---

## วิธีที่ 2: ลิงก์ถาวรด้วยโดเมนของตัวเอง + เปิดพร้อม Windows (Named Tunnel)

1. ล็อกอิน Cloudflare Zero Trust (ฟรี):
   - เข้า [https://one.dash.cloudflare.com](https://one.dash.cloudflare.com) -> **Networks** -> **Tunnels** -> **Create a tunnel** -> เลือก **Cloudflared**
2. ตั้งชื่อ Tunnel (เช่น `soc-vision-local`) แล้วคัดลอกคำสั่งติดตั้ง Service บน Windows (รันใน PowerShell แบบ Administrator):
   ```powershell
   cloudflared service install <TOKEN_จากหน้า_Cloudflare>
   ```
3. ในแท็บ **Public Hostname** ของ Tunnel กด **Add a public hostname**:
   - Subdomain / Domain: เช่น `soc-cam.yourdomain.com`
   - Service Type: `HTTP`
   - URL: `localhost:8088`
4. (แนะนำเพิ่มความปลอดภัยชั้นที่ 2) ไปที่ **Access -> Applications** ใน Cloudflare Zero Trust แล้วเพิ่มนโยบายอนุญาตเฉพาะอีเมลเจ้าหน้าที่ รพ. ควบคู่กับรหัส PIN ในแอป
