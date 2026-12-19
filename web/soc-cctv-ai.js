/* SOC CCTV AI Vision & ALPR Command Center — window.SOCCctvAi
   Futuristic tactical monitor for 18 NVR6 cameras (192.168.25.205):
     • Plate Capture (3):  FD-OD-1-1, FD-OD-2-1, FD-OD-2-2
     • Hybrid Plate+Park (4): FD-OD-2-7, FD-OD-5-2, FD-OD-5-5, FD-OD-5-6
     • Parking & Person Exit (11): FD-OD-1-3..1-8, FD-OD-2-3..2-6, FD-OD-2-8
   Zero-token local Python RTSP agent pushes compressed dual-evidence frames to /api/cctv-ai
   (or import local captures/ folder directly in browser). */
(function (root) {
  'use strict';

  var NVR_IP = '192.168.25.205';
  var STAFF_STORAGE_KEY = 'soc_cctv_ai_staff_v1';

  var CAMERAS = [
    { id: 'FD-OD-1-1', ch: 1,  role: 'plate',  zone: 'ทางเข้า โซน 1', label: 'เก็บป้ายทะเบียน' },
    { id: 'FD-OD-2-1', ch: 10, role: 'plate',  zone: 'ทางเข้า โซน 2', label: 'เก็บป้ายทะเบียน' },
    { id: 'FD-OD-2-2', ch: 11, role: 'plate',  zone: 'ทางเข้า โซน 2', label: 'เก็บป้ายทะเบียน' },
    { id: 'FD-OD-2-7', ch: 16, role: 'hybrid', zone: 'ลานจอด โซน 2',  label: 'ผสม ป้าย + จอด' },
    { id: 'FD-OD-5-2', ch: 27, role: 'hybrid', zone: 'ลานจอด โซน 5',  label: 'ผสม ป้าย + จอด' },
    { id: 'FD-OD-5-5', ch: 30, role: 'hybrid', zone: 'ลานจอด โซน 5',  label: 'ผสม ป้าย + จอด' },
    { id: 'FD-OD-5-6', ch: 31, role: 'hybrid', zone: 'ลานจอด โซน 5',  label: 'ผสม ป้าย + จอด' },
    { id: 'FD-OD-1-3', ch: 3,  role: 'park',   zone: 'ลานจอด โซน 1',  label: 'ดูจุดจอด + คนลงรถ' },
    { id: 'FD-OD-1-4', ch: 4,  role: 'park',   zone: 'ลานจอด โซน 1',  label: 'ดูจุดจอด + คนลงรถ' },
    { id: 'FD-OD-1-5', ch: 5,  role: 'park',   zone: 'ลานจอด โซน 1',  label: 'ดูจุดจอด + คนลงรถ' },
    { id: 'FD-OD-1-6', ch: 6,  role: 'park',   zone: 'ลานจอด โซน 1',  label: 'ดูจุดจอด + คนลงรถ' },
    { id: 'FD-OD-1-7', ch: 7,  role: 'park',   zone: 'ลานจอด โซน 1',  label: 'ดูจุดจอด + คนลงรถ' },
    { id: 'FD-OD-1-8', ch: 8,  role: 'park',   zone: 'ลานจอด โซน 1',  label: 'ดูจุดจอด + คนลงรถ' },
    { id: 'FD-OD-2-3', ch: 12, role: 'park',   zone: 'ลานจอด โซน 2',  label: 'ดูจุดจอด + คนลงรถ' },
    { id: 'FD-OD-2-4', ch: 13, role: 'park',   zone: 'ลานจอด โซน 2',  label: 'ดูจุดจอด + คนลงรถ' },
    { id: 'FD-OD-2-5', ch: 14, role: 'park',   zone: 'ลานจอด โซน 2',  label: 'ดูจุดจอด + คนลงรถ' },
    { id: 'FD-OD-2-6', ch: 15, role: 'park',   zone: 'ลานจอด โซน 2',  label: 'ดูจุดจอด + คนลงรถ' },
    { id: 'FD-OD-2-8', ch: 17, role: 'park',   zone: 'ลานจอด โซน 2',  label: 'ดูจุดจอด + คนลงรถ' }
  ];

  function escapeHtml(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;');
  }

  function normalizePlate(raw) {
    return String(raw == null ? '' : raw).replace(/[\s\-_.,]+/g, '').toUpperCase();
  }

  function parseStaffLines(text) {
    var out = [];
    String(text || '').split(/\r?\n/).forEach(function (line) {
      var trimmed = line.trim();
      if (!trimmed || trimmed.charAt(0) === '#') return;
      var parts = trimmed.split(/[,\t|]+/).map(function (x) { return x.trim(); });
      if (!parts[0]) return;
      out.push({
        plate: parts[0],
        norm: normalizePlate(parts[0]),
        name: parts[1] || 'เจ้าหน้าที่',
        dept: parts[2] || ''
      });
    });
    return out;
  }

  function matchStaff(plate, staffList) {
    var norm = normalizePlate(plate);
    if (!norm || !Array.isArray(staffList)) return null;
    for (var i = 0; i < staffList.length; i++) {
      var s = staffList[i];
      var sn = s.norm || normalizePlate(s.plate);
      if (sn && (norm === sn || norm.indexOf(sn) >= 0 || sn.indexOf(norm) >= 0)) {
        return { name: s.name || 'เจ้าหน้าที่', dept: s.dept || '' };
      }
    }
    return null;
  }

  function enrichEvents(events, staffList) {
    return (Array.isArray(events) ? events : []).map(function (ev) {
      if (ev.staffName) return Object.assign({}, ev, { isStaff: true });
      var m = matchStaff(ev.plate, staffList);
      if (m) return Object.assign({}, ev, { staffName: m.name, staffDept: m.dept, isStaff: true });
      return ev;
    });
  }

  function computeStats(events) {
    var list = Array.isArray(events) ? events : [];
    var staff = 0, unknown = 0, dual = 0, verified = 0, alert = 0;
    var byCam = {};
    list.forEach(function (ev) {
      if (ev.isStaff || ev.staffName) staff++; else unknown++;
      if (ev.carImg && ev.personImg) dual++;
      if (ev.status === 'verified') verified++;
      if (ev.status === 'alert') alert++;
      [ev.entryCam, ev.parkCam].forEach(function (c) {
        if (c) byCam[c] = (byCam[c] || 0) + 1;
      });
    });
    return { total: list.length, staff: staff, unknown: unknown, dual: dual, verified: verified, alert: alert, byCam: byCam };
  }

  function filterEvents(events, opts) {
    var o = opts || {};
    var q = String(o.query || '').trim().toLowerCase();
    var qNorm = normalizePlate(o.query || '');
    var cam = String(o.camera || '').trim();
    var tab = String(o.tab || 'all');
    var date = String(o.date || '').trim();
    return (Array.isArray(events) ? events : []).filter(function (ev) {
      if (date && ev.date !== date) return false;
      if (cam && ev.entryCam !== cam && ev.parkCam !== cam) return false;
      if (tab === 'staff' && !(ev.isStaff || ev.staffName)) return false;
      if (tab === 'unknown' && (ev.isStaff || ev.staffName)) return false;
      if (tab === 'dual' && !(ev.carImg && ev.personImg)) return false;
      if (tab === 'alert' && ev.status !== 'alert') return false;
      if (tab === 'verified' && ev.status !== 'verified') return false;
      if (q) {
        var hay = [ev.plate, ev.province, ev.staffName, ev.staffDept, ev.entryCam, ev.parkCam, ev.zone, ev.note].join(' ').toLowerCase();
        var plateMatch = qNorm && normalizePlate(ev.plate).indexOf(qNorm) >= 0;
        if (!plateMatch && hay.indexOf(q) < 0) return false;
      }
      return true;
    });
  }

  function formatTime(ts) {
    var d = new Date(Number(ts) || Date.now());
    var hh = String(d.getHours()).padStart(2, '0');
    var mm = String(d.getMinutes()).padStart(2, '0');
    var ss = String(d.getSeconds()).padStart(2, '0');
    return hh + ':' + mm + ':' + ss;
  }

  function formatThaiDate(iso) {
    var p = String(iso || '').split('-');
    if (p.length !== 3) return iso || '—';
    return Number(p[2]) + '/' + Number(p[1]) + '/' + (Number(p[0]) + 543);
  }

  function camWithCh(camId) {
    var id = String(camId || '').trim();
    if (!id) return '—';
    for (var i = 0; i < CAMERAS.length; i++) {
      if (CAMERAS[i].id === id) return 'D' + CAMERAS[i].ch + ' · ' + id;
    }
    return id;
  }

  function formatRoutePath(ev) {
    if (!ev) return '—';
    var rp = Array.isArray(ev.routePath) ? ev.routePath.filter(Boolean) : [];
    if (rp.length >= 2) return rp.map(camWithCh).join(' → ');
    var a = ev.entryCam ? camWithCh(ev.entryCam) : '';
    var b = ev.parkCam && ev.parkCam !== ev.entryCam ? camWithCh(ev.parkCam) : '';
    if (a && b) return a + ' → ' + b;
    return a || b || '—';
  }

  function syncCamerasFromServer(list) {
    if (!Array.isArray(list) || !list.length) return false;
    var next = [];
    for (var i = 0; i < list.length; i++) {
      var c = list[i];
      if (!c || !c.id) continue;
      next.push({
        id: String(c.id),
        ch: Number(c.ch) || (i + 1),
        role: String(c.role || 'hybrid'),
        zone: String(c.zone || ('NVR6 ช่อง D' + (c.ch || (i + 1)))),
        label: String(c.label || 'ผสม ป้าย + จอด'),
        roleSource: String(c.roleSource || ''),
        angleNote: String(c.angleNote || ''),
        enabled: c.enabled !== false
      });
    }
    if (!next.length) return false;
    CAMERAS = next;
    return true;
  }

  function resolveRemoteCameras(preset, singleCam) {
    if (preset === 'one') return [String(singleCam || (CAMERAS[0] && CAMERAS[0].id) || 'FD-OD-2-7').trim().toUpperCase()];
    if (preset === 'hybrid') return CAMERAS.filter(function (c) { return c.role === 'hybrid'; }).map(function (c) { return c.id; });
    if (preset === 'plate') return CAMERAS.filter(function (c) { return c.role === 'plate'; }).map(function (c) { return c.id; });
    if (preset === 'person') return CAMERAS.filter(function (c) { return c.role === 'person'; }).map(function (c) { return c.id; });
    return [];
  }

  function calcRangeMinutes(startHHMM, endHHMM) {
    var m1 = /^(\d{1,2}):(\d{2})$/.exec(String(startHHMM || '').trim());
    var m2 = /^(\d{1,2}):(\d{2})$/.exec(String(endHHMM || '').trim());
    if (!m1 || !m2) return 0;
    var a = Number(m1[1]) * 60 + Number(m1[2]);
    var b = Number(m2[1]) * 60 + Number(m2[2]);
    if (a > 1440 || b > 1440) return 0;
    var diff = b - a;
    return diff > 0 ? diff : (diff === 0 ? 0 : diff + 1440);
  }

  function formatDurationThai(totalSec) {
    var s = Math.max(0, Math.round(Number(totalSec) || 0));
    if (s <= 0) return '0 วิ';
    if (s < 60) return s + ' วิ';
    var mins = Math.floor(s / 60);
    var remS = s % 60;
    if (mins < 60) return remS > 0 ? (mins + ' นาที ' + remS + ' วิ') : (mins + ' นาที');
    var hrs = Math.floor(mins / 60);
    var remM = mins % 60;
    return remM > 0 ? (hrs + ' ชม. ' + remM + ' นาที') : (hrs + ' ชม.');
  }

  var MISSION_LABELS = {
    plate_person: 'จับทะเบียน + ตามไปจุดจอด + แคปคนลงจากรถ',
    plate_only: 'จับป้ายทะเบียนทุกคัน',
    person_only: 'ตรวจจับบุคคล / ตามหาคน'
  };

  function estimateJobTiming(mode, camCount, rangeMin, mission) {
    var n = Math.max(1, Number(camCount) || CAMERAS.length);
    var mLabel = MISSION_LABELS[mission] || MISSION_LABELS.plate_person;
    if (mode === 'test') {
      return '📸 ดึงภาพสด 1 เฟรมพร้อมกรอบ AI · ใช้เวลาประมาณ ~3–5 วินาที';
    }
    if (mode === 'playback') {
      var m = Math.max(1, Number(rangeMin) || 0);
      return '⏳ สแกนย้อนหลัง ' + m + ' นาที × ' + n + ' กล้อง · ภารกิจ: ' + mLabel + ' · ระบบจะคำนวณเวลาคงเหลือจริง (อีกกี่นาทีจบงาน) ให้อัตโนมัติทันทีที่เริ่มรัน';
    }
    if (n > 4) {
      var cycleMin = Math.max(1, Math.round((n * 20) / 60));
      return '📡 ดูสดต่อเนื่องไม่จำกัดเวลา (จนกว่าจะกดหยุด) · ภารกิจ: ' + mLabel + ' · วนตามครบ ' + n + ' กล้องต่อเนื่อง (~' + cycleMin + ' นาที/รอบบน CPU หรือพร้อมกันทุกกล้องถ้ามี GPU)';
    }
    return '📡 ดูสดต่อเนื่องไม่จำกัดเวลา (จนกว่าจะกดหยุด) · ภารกิจ: ' + mLabel + ' · เฝ้าพร้อมกัน ' + n + ' กล้องตลอดเวลา';
  }

  function buildDemoLiveFrame(tick) {
    var step = Math.abs(Number(tick) || 0) % 4;
    var carX = [110, 215, 225, 225][step];
    var showPlate = step >= 1;
    var showPerson = step >= 2;
    var savedOk = step === 3;
    var sec = 10 + (Math.abs(Number(tick) || 0) * 8) % 50;
    var clipTime = '06:14:' + String(sec).padStart(2, '0');
    var pct = Math.min(96, 18 + (Math.abs(Number(tick) || 0) * 3) % 72);
    var etaSec = Math.max(25, Math.round((100 - pct) * 4.2));
    var stageLabel = [
      '1/4 ตรวจพบรถขับเข้าช่องจอด D16 (YOLO11)',
      '2/4 ล็อกรถ + อ่านป้ายทะเบียน ฉจ 8794 (96%)',
      '3/4 ตรวจพบคนลงจากรถข้างตัวรถ (PERSON)',
      '4/4 บันทึกหลักฐานคู่ 2 ช็อตส่งขึ้นเว็บแล้ว!'
    ][step];
    var svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 640 360">'
      + '<defs><linearGradient id="dbg" x1="0" y1="0" x2="0" y2="1"><stop offset="0%" stop-color="#1e293b"/><stop offset="100%" stop-color="#0f172a"/></linearGradient></defs>'
      + '<rect width="640" height="360" fill="url(#dbg)"/>'
      + '<path d="M 70 330 L 180 140 L 470 140 L 580 330 Z" fill="#1e293b" stroke="#334155" stroke-width="2"/>'
      + '<line x1="210" y1="330" x2="270" y2="155" stroke="#475569" stroke-width="2" stroke-dasharray="10 8"/>'
      + '<line x1="430" y1="330" x2="375" y2="155" stroke="#475569" stroke-width="2" stroke-dasharray="10 8"/>'
      + '<rect x="0" y="0" width="640" height="28" fill="#09111d" fill-opacity="0.9"/>'
      + '<text x="12" y="19" fill="#e2f3ff" font-family="monospace" font-size="13" font-weight="bold">D16 FD-OD-2-7 | PLAYBACK ' + clipTime + ' | CAR:1 PERSON:' + (showPerson ? 1 : 0) + ' | ' + pct + '%</text>'
      + '<g transform="translate(' + carX + ',158)">'
      + '<rect x="0" y="28" width="190" height="72" rx="14" fill="#cbd5e1" stroke="#94a3b8" stroke-width="2"/>'
      + '<rect x="28" y="4" width="128" height="38" rx="10" fill="#e2e8f0" stroke="#94a3b8" stroke-width="2"/>'
      + '<rect x="64" y="76" width="62" height="16" rx="3" fill="#ffffff" stroke="#0f8a99" stroke-width="1.5"/>'
      + '<text x="95" y="88" text-anchor="middle" fill="#0f172a" font-family="sans-serif" font-size="10" font-weight="bold">ฉจ 8794</text>'
      + '<rect x="-8" y="-6" width="206" height="114" rx="8" fill="none" stroke="#14b8a6" stroke-width="3"/>'
      + '<rect x="-8" y="-26" width="' + (showPlate ? 148 : 82) + '" height="20" rx="4" fill="#0f8a99"/>'
      + '<text x="0" y="-12" fill="#ffffff" font-family="monospace" font-size="11.5" font-weight="bold">' + (showPlate ? 'CAR #12 [PLATE OK]' : 'CAR #12') + '</text>'
      + '</g>'
      + (showPerson
        ? ('<g transform="translate(432,162)">'
          + '<circle cx="24" cy="18" r="11" fill="#fde68a"/>'
          + '<rect x="11" y="32" width="26" height="44" rx="8" fill="#38bdf8"/>'
          + '<rect x="13" y="76" width="9" height="28" rx="3" fill="#1e3a8a"/>'
          + '<rect x="26" y="76" width="9" height="28" rx="3" fill="#1e3a8a"/>'
          + '<rect x="0" y="-4" width="48" height="114" rx="6" fill="none" stroke="#f59e0b" stroke-width="3"/>'
          + '<rect x="0" y="-24" width="62" height="20" rx="4" fill="#d97706"/>'
          + '<text x="6" y="-10" fill="#ffffff" font-family="monospace" font-size="11" font-weight="bold">PERSON</text>'
          + '</g>')
        : '')
      + '<rect x="14" y="318" width="612" height="30" rx="8" fill="' + (savedOk ? '#065f46' : '#0f172a') + '" fill-opacity="0.88" stroke="' + (savedOk ? '#34d399' : '#334155') + '"/>'
      + '<text x="26" y="338" fill="#f8fafc" font-family="sans-serif" font-size="12.5" font-weight="bold">' + stageLabel + '</text>'
      + '</svg>';
    return {
      img: 'data:image/svg+xml;charset=UTF-8,' + encodeURIComponent(svg),
      cam: 'FD-OD-2-7 (D16)',
      mode: 'playback',
      capturedAt: Date.now(),
      updatedAt: Date.now(),
      cars: 1,
      persons: showPerson ? 1 : 0,
      clipTime: clipTime,
      progressPct: pct,
      etaSec: etaSec,
      frameSeq: (Math.abs(Number(tick) || 0) + 1),
      message: stageLabel
    };
  }

  function makeHudPlaceholderSvg(kind, camId, plateText, timeText) {
    var isCar = kind === 'car';
    var accent = isCar ? '#0f8a99' : '#2b9270';
    var label = isCar ? 'จับป้ายทะเบียน · ' + (plateText || 'กำลังอ่าน') : 'จับจังหวะคนลงจากรถ';
    var svg = '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 640 360">'
      + '<defs><linearGradient id="bg" x1="0" y1="0" x2="1" y2="1">'
      + '<stop offset="0%" stop-color="#f8fafc"/><stop offset="100%" stop-color="#e2e8f0"/></linearGradient>'
      + '<pattern id="grid" width="32" height="32" patternUnits="userSpaceOnUse">'
      + '<path d="M 32 0 L 0 0 0 32" fill="none" stroke="rgba(15,23,42,0.06)" stroke-width="1"/></pattern></defs>'
      + '<rect width="640" height="360" fill="url(#bg)"/>'
      + '<rect width="640" height="360" fill="url(#grid)"/>'
      + '<rect x="136" y="84" width="368" height="192" rx="12" fill="#ffffff" fill-opacity="0.72" stroke="' + accent + '" stroke-width="2" stroke-dasharray="10 6"/>'
      + '<path d="M136 116 V84 H168 M504 116 V84 H472 M136 244 V276 H168 M504 244 V276 H472" fill="none" stroke="' + accent + '" stroke-width="4"/>'
      + '<text x="320" y="168" fill="#0f172a" font-family="sans-serif" font-size="26" font-weight="700" text-anchor="middle">' + escapeHtml(isCar ? (plateText || 'รถยนต์') : 'ภาพผู้ขับขี่ลงจากรถ') + '</text>'
      + '<text x="320" y="204" fill="' + accent + '" font-family="sans-serif" font-size="14" font-weight="600" text-anchor="middle">' + escapeHtml(label) + '</text>'
      + '<text x="20" y="34" fill="#475569" font-family="monospace" font-size="13" font-weight="600">' + escapeHtml(camWithCh(camId) + ' · ' + timeText) + '</text>'
      + '<text x="620" y="340" fill="#64748b" font-family="sans-serif" font-size="12" text-anchor="end">ภาพตัวอย่างสำหรับพรีวิว UI</text>'
      + '</svg>';
    return 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(svg);
  }

  function buildSampleEvents() {
    var now = Date.now();
    var today = new Date(now + 7 * 3600 * 1000).toISOString().slice(0, 10);
    var rows = [
      { id: 'demo_1', date: today, capturedAt: now - 4 * 60000, plate: 'ฉจ 8794', province: 'ชลบุรี', plateConf: 96, entryCam: 'FD-OD-2-1', parkCam: 'FD-OD-2-4', zone: 'ลานจอด โซน 2', vehicleType: 'SUV', vehicleColor: 'ขาว', routePath: ['FD-OD-2-1', 'FD-OD-2-4', 'FD-OD-2-7'], matchScore: 93, matchReason: 'Re-ID ภาพรถ 91% + ผังกล้องต่อเนื่อง', exitProof: 'spawn_at_door_parked', visitCount: 5, driverMatch: 'ตรงผู้ขับเดิม 89%', driverOutfit: 'เสื้อสีขาว · กางเกงสีดำ', staffName: 'พญ. ตัวอย่าง (พรีวิว)', staffDept: 'OPD', isStaff: true, status: 'verified', note: 'พรีวิวตัวอย่าง: กล้องส่งต่อข้ามจุดอัตโนมัติและยืนยันคนลงจากประตูรถคันนี้', source: 'demo' },
      { id: 'demo_2', date: today, capturedAt: now - 16 * 60000, plate: 'กข 4521', province: 'ระยอง', plateConf: 91, entryCam: 'FD-OD-1-1', parkCam: 'FD-OD-1-6', zone: 'ลานจอด โซน 1', vehicleType: 'เก๋ง', vehicleColor: 'เทา', routePath: ['FD-OD-1-1', 'FD-OD-1-4', 'FD-OD-1-6'], matchScore: 86, matchReason: 'Re-ID ภาพรถ 84% + ผังกล้องต่อเนื่อง', exitProof: 'spawn_at_door_parked', visitCount: 2, driverMatch: 'ผู้ขับลักษณะต่างจากเดิม (61%)', driverOutfit: 'เสื้อสีแดง · กางเกงสีดำ', staffName: '', staffDept: '', isStaff: false, status: 'alert', note: 'พรีวิวตัวอย่าง: ไม่พบในทะเบียนเจ้าหน้าที่ — รอตรวจยืนยัน', source: 'demo' },
      { id: 'demo_3', date: today, capturedAt: now - 31 * 60000, plate: 'ขค 9012', province: 'ชลบุรี', plateConf: 94, entryCam: 'FD-OD-5-2', parkCam: 'FD-OD-5-5', zone: 'ลานจอด โซน 5', vehicleType: 'กระบะ', vehicleColor: 'ดำ', routePath: ['FD-OD-5-2', 'FD-OD-5-5'], matchScore: 95, matchReason: 'ตรงเลขทะเบียนข้ามกล้อง', exitProof: 'spawn_at_door', visitCount: 1, driverMatch: 'บันทึกผู้ขับครั้งแรกของรถคันนี้', driverOutfit: 'เสื้อสีน้ำเงิน · กางเกงสีเทา', staffName: 'คุณสมชาย (พรีวิว)', staffDept: 'วิศวกรรม', isStaff: true, status: 'pending', note: 'พรีวิวตัวอย่าง: กล้องโซน 5 ผสมจับป้าย + จุดจอด', source: 'demo' }
    ];
    return rows.map(function (r) {
      var t = formatTime(r.capturedAt);
      return Object.assign({}, r, {
        carImg: makeHudPlaceholderSvg('car', r.entryCam, r.plate, t),
        personImg: makeHudPlaceholderSvg('person', r.parkCam, r.plate, t)
      });
    });
  }

  function buildAgentSnippet(apiUrl) {
    return [
      '# สคริปต์ส่งผลจากคอมกล้อง NVR6 (' + NVR_IP + ') ขึ้นหน้า "SOC Vision AI" (0 โทเค้น)',
      'import base64, requests',
      '',
      'API_URL = "' + (apiUrl || 'http://127.0.0.1:8088/api/cctv-ai') + '"',
      '# 100% Local LAN Server — ไม่ต้องใช้ Cloud API Key',
      '',
      'def img_to_data_url(path):',
      '    with open(path, "rb") as f:',
      '        return "data:image/jpeg;base64," + base64.b64encode(f.read()).decode()',
      '',
      'def push_detection(plate, entry_cam, park_cam, car_jpg, person_jpg, conf=90):',
      '    payload = {',
      '        "action": "ingest",',
      '        "event": {',
      '            "plate": plate, "plateConf": conf,',
      '            "entryCam": entry_cam, "parkCam": park_cam,',
      '            "carImg": img_to_data_url(car_jpg),',
      '            "personImg": img_to_data_url(person_jpg)',
      '        }',
      '    }',
      '    r = requests.post(API_URL, json=payload, headers={"x-cctv-key": CCTV_KEY}, timeout=15)',
      '    return r.json()'
    ].join('\n');
  }

  function ensureStyles() {
    if (typeof document === 'undefined' || document.getElementById('soc-cctv-ai-styles')) return;
    var css = [
      '.scai-wrap { display: flex; flex-direction: column; gap: 14px; color: var(--text); font-size: 13px; min-width: 0; }',
      '.scai-hero { border-radius: 16px; border: 1px solid var(--line); border-top: 3px solid var(--accent); background: var(--panel); box-shadow: var(--card-shadow); padding: 15px 18px; display: flex; flex-direction: column; gap: 12px; }',
      '.scai-hero-bar { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px 14px; }',
      '.scai-title-row { display: flex; align-items: center; gap: 9px; flex-wrap: wrap; }',
      '.scai-badge-live { display: inline-flex; align-items: center; gap: 7px; padding: 4px 11px; border-radius: 99px; font-size: 11.5px; font-weight: 700; background: var(--accent-soft); border: 1px solid var(--accent-line); color: var(--accent); }',
      '.scai-dot { width: 8px; height: 8px; border-radius: 50%; background: var(--accent); flex-shrink: 0; }',
      '.scai-badge-live.is-ok { background: rgba(43,146,112,0.12); border-color: rgba(43,146,112,0.38); color: var(--ok); }',
      '.scai-badge-live.is-ok .scai-dot { background: var(--ok); }',
      '.scai-badge-live.is-demo, .scai-badge-live.is-warn { background: rgba(168,128,42,0.12); border-color: rgba(168,128,42,0.4); color: var(--warn); }',
      '.scai-badge-live.is-demo .scai-dot, .scai-badge-live.is-warn .scai-dot { background: var(--warn); }',
      '.scai-badge-live.is-err { background: rgba(192,75,56,0.12); border-color: rgba(192,75,56,0.4); color: var(--danger); }',
      '.scai-badge-live.is-err .scai-dot { background: var(--danger); animation: none; }',
      '.scai-tele { font-size: 12px; color: var(--muted); display: flex; flex-wrap: wrap; gap: 6px 14px; }',
      '.scai-tele b { color: var(--text); font-weight: 600; }',
      '.scai-actions { display: flex; flex-wrap: wrap; gap: 7px; align-items: center; }',
      '.scai-btn { min-height: 34px; padding: 0 12px; border-radius: 9px; border: 1px solid var(--line-2); background: var(--panel); color: var(--text); cursor: pointer; font-size: 12px; font-weight: 500; display: inline-flex; align-items: center; gap: 6px; transition: all 140ms ease; }',
      '.scai-btn:hover:not(:disabled) { border-color: var(--accent); color: var(--accent); }',
      '.scai-btn:disabled { opacity: 0.5; cursor: not-allowed; }',
      '.scai-btn.primary { background: var(--accent); border-color: var(--accent); color: #ffffff; font-weight: 600; }',
      '.scai-btn.primary:hover:not(:disabled) { filter: brightness(1.06); color: #ffffff; }',
      '.scai-btn.soft { background: var(--accent-soft); border-color: var(--accent-line); color: var(--accent); font-weight: 600; }',
      '.scai-btn.ok { background: rgba(43,146,112,0.12); border-color: rgba(43,146,112,0.4); color: var(--ok); font-weight: 600; }',
      '.scai-btn.warn { background: rgba(168,128,42,0.12); border-color: rgba(168,128,42,0.42); color: var(--warn); font-weight: 600; }',
      '.scai-btn.danger { background: rgba(192,75,56,0.1); border-color: rgba(192,75,56,0.4); color: var(--danger); font-weight: 600; }',
      '.scai-status-bar { padding: 10px 14px; border-radius: 12px; background: var(--panel-2); border: 1px solid var(--line); border-left: 3.5px solid var(--accent); display: flex; flex-direction: column; gap: 6px; font-variant-numeric: tabular-nums; }',
      '.scai-status-row { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; font-size: 12.5px; }',
      '.scai-status-telemetry { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 4px 10px; font-size: 12px; color: var(--text); min-height: 18px; font-variant-numeric: tabular-nums; }',
      '.scai-status-msg { font-size: 12px; font-family: "IBM Plex Mono", monospace; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; min-height: 18px; }',
      '.scai-prog-track { height: 6px; border-radius: 99px; background: var(--line); overflow: hidden; }',
      '.scai-prog-fill { height: 100%; border-radius: 99px; background: linear-gradient(90deg, var(--accent), var(--ok)); }',
      '.scai-kpis { display: grid; grid-template-columns: repeat(auto-fit, minmax(165px, 1fr)); gap: 10px; }',
      '.scai-kpi { border-radius: 12px; border: 1px solid var(--line); border-top: 2.5px solid transparent; background: var(--panel-2); padding: 11px 13px; display: flex; flex-direction: column; gap: 2px; cursor: pointer; text-align: left; }',
      '.scai-kpi:hover { border-color: var(--accent-line); background: var(--panel); }',
      '.scai-kpi.is-active { background: var(--panel); border-color: var(--accent-line); box-shadow: 0 2px 8px rgba(15,138,153,0.1); }',
      '.scai-kpi-lbl { font-size: 11.5px; color: var(--muted); font-weight: 600; }',
      '.scai-kpi-val { font-family: "IBM Plex Mono", monospace; font-size: 23px; font-weight: 700; line-height: 1.15; font-variant-numeric: tabular-nums; }',
      '.scai-kpi-sub { font-size: 11px; color: var(--muted); }',
      '.scai-panel { border-radius: 16px; border: 1px solid var(--line); background: var(--panel); box-shadow: var(--card-shadow); padding: 16px 18px; display: flex; flex-direction: column; gap: 13px; min-width: 0; }',
      '.scai-panel-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px; }',
      /* Detail Monitor Screen */
      '.scai-monitor-grid { display: grid; grid-template-columns: minmax(0, 1.55fr) minmax(290px, 1fr); gap: 14px; align-items: start; }',
      '.scai-monitor-box { border-radius: 13px; border: 1px solid var(--line-2); background: var(--panel-2); padding: 11px; display: flex; flex-direction: column; gap: 10px; }',
      '.scai-monitor-screens { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; }',
      '.scai-screen { position: relative; border-radius: 10px; overflow: hidden; border: 1px solid var(--line-2); background: #eef2f6; aspect-ratio: 16 / 9; cursor: zoom-in; }',
      '.scai-screen img { width: 100%; height: 100%; object-fit: cover; display: block; }',
      '.scai-screen-tag { position: absolute; left: 8px; top: 8px; font-family: "IBM Plex Mono", monospace; font-size: 10.5px; font-weight: 700; padding: 3px 8px; border-radius: 7px; background: rgba(15,23,42,0.78); color: #ffffff; backdrop-filter: blur(4px); }',
      '.scai-screen-tag.person { background: rgba(15,118,110,0.86); }',
      '.scai-screen-foot { position: absolute; left: 8px; right: 8px; bottom: 8px; display: flex; justify-content: space-between; gap: 6px; pointer-events: none; }',
      '.scai-screen-pill { font-size: 10.5px; font-weight: 600; padding: 2px 7px; border-radius: 6px; background: rgba(255,255,255,0.92); color: #0f172a; border: 1px solid rgba(15,23,42,0.12); font-variant-numeric: tabular-nums; }',
      '.scai-screen-empty { width: 100%; height: 100%; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 5px; color: var(--muted); font-size: 12px; text-align: center; padding: 12px; }',
      '.scai-inspect { border-radius: 13px; border: 1px solid var(--line); background: var(--panel); padding: 14px; display: flex; flex-direction: column; gap: 12px; }',
      '.scai-plate-badge { display: inline-flex; align-items: center; gap: 8px; padding: 5px 12px; border-radius: 9px; border: 2px solid #1e293b; background: #ffffff; color: #0f172a; font-family: "IBM Plex Mono", monospace; font-size: 16px; font-weight: 700; letter-spacing: 0.6px; box-shadow: 0 1px 2px rgba(15,23,42,0.08); }',
      '.scai-plate-badge.sm { font-size: 13px; padding: 3px 9px; border-width: 1.5px; }',
      '.scai-plate-prov { font-family: inherit; font-size: 11px; font-weight: 600; color: #475569; border-left: 1px solid #cbd5e1; padding-left: 7px; }',
      '.scai-conf { font-family: "IBM Plex Mono", monospace; font-size: 11px; padding: 3px 8px; border-radius: 99px; background: var(--accent-soft); color: var(--accent); font-weight: 700; }',
      '.scai-timeline { display: flex; flex-direction: column; gap: 10px; border-left: 2px solid var(--line-2); margin-left: 7px; padding-left: 14px; }',
      '.scai-tl-item { position: relative; display: flex; flex-direction: column; gap: 2px; }',
      '.scai-tl-dot { position: absolute; left: -21px; top: 3px; width: 10px; height: 10px; border-radius: 50%; background: var(--accent); border: 2px solid var(--panel); box-shadow: 0 0 0 1px var(--accent); }',
      '.scai-tl-dot.ok { background: var(--ok); box-shadow: 0 0 0 1px var(--ok); }',
      '.scai-tl-dot.warn { background: var(--warn); box-shadow: 0 0 0 1px var(--warn); }',
      '.scai-tl-title { font-size: 12px; font-weight: 700; color: var(--text); }',
      '.scai-tl-sub { font-size: 12px; color: var(--muted); line-height: 1.45; }',
      /* 18-Camera Matrix */
      '.scai-cam-groups { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 10px; }',
      '.scai-cam-group { border-radius: 12px; border: 1px solid var(--line); background: var(--panel-2); padding: 10px 12px; display: flex; flex-direction: column; gap: 8px; }',
      '.scai-cam-gtitle { font-size: 12px; font-weight: 700; color: var(--text); }',
      '.scai-cam-chips { display: flex; flex-wrap: wrap; gap: 6px; }',
      '.scai-cam-chip { border: 1px solid var(--line-2); background: var(--panel); color: var(--text); border-radius: 8px; padding: 4px 8px; font-family: "IBM Plex Mono", monospace; font-size: 11.5px; cursor: pointer; display: inline-flex; align-items: center; gap: 5px; transition: all 120ms ease; }',
      '.scai-cam-chip:hover { border-color: var(--accent); color: var(--accent); }',
      '.scai-cam-chip.active { background: var(--accent); border-color: var(--accent); color: #ffffff; font-weight: 700; }',
      '.scai-cam-chip.active .scai-cam-cnt { background: rgba(255,255,255,0.22); color: #ffffff; }',
      '.scai-cam-chip.is-selected { border-color: var(--ok); background: rgba(43,146,112,0.08); }',
      '.scai-cam-chip.is-scanning { border-color: var(--accent); box-shadow: 0 0 0 2px var(--accent-soft); }',
      '.scai-cam-chip.is-relay { border-color: #0284c7; background: rgba(2,132,199,0.08); box-shadow: 0 0 0 2px rgba(2,132,199,0.14); }',
      '.scai-cam-cnt { font-size: 10px; padding: 0 6px; border-radius: 99px; background: var(--accent-soft); color: var(--accent); font-weight: 700; }',
      /* Filter & Detailed Table */
      '.scai-toolbar { display: flex; flex-wrap: wrap; align-items: center; gap: 8px; }',
      '.scai-input { min-height: 35px; padding: 0 11px; border-radius: 9px; border: 1px solid var(--line-2); background: var(--panel); color: var(--text); font-size: 12.5px; }',
      '.scai-tabs { display: inline-flex; flex-wrap: wrap; gap: 5px; }',
      '.scai-tab { min-height: 32px; padding: 0 11px; border-radius: 99px; border: 1px solid var(--line-2); background: var(--panel); color: var(--muted); cursor: pointer; font-size: 12px; font-weight: 500; }',
      '.scai-tab.active { background: var(--accent-soft); border-color: var(--accent-line); color: var(--accent); font-weight: 700; }',
      '.scai-table-wrap { overflow-x: auto; border: 1px solid var(--line); border-radius: 12px; }',
      '.scai-table { width: 100%; border-collapse: collapse; font-size: 12.5px; min-width: 720px; }',
      '.scai-table th { text-align: left; padding: 10px 12px; background: var(--panel-2); color: var(--muted); font-weight: 600; font-size: 11.5px; border-bottom: 1px solid var(--line); white-space: nowrap; }',
      '.scai-table td { padding: 10px 12px; border-bottom: 1px solid var(--line); vertical-align: middle; }',
      '.scai-table tr:last-child td { border-bottom: none; }',
      '.scai-table tbody tr { cursor: pointer; transition: background 120ms ease; }',
      '.scai-table tbody tr:hover { background: var(--panel-2); }',
      '.scai-table tbody tr.is-active { background: var(--accent-soft); }',
      '.scai-thumbs { display: inline-flex; gap: 5px; }',
      '.scai-thumb { width: 58px; height: 34px; border-radius: 6px; overflow: hidden; border: 1px solid var(--line-2); background: var(--panel-2); flex-shrink: 0; display: inline-flex; align-items: center; justify-content: center; font-size: 11px; color: var(--muted); }',
      '.scai-thumb img { width: 100%; height: 100%; object-fit: cover; display: block; }',
      '.scai-status { display: inline-flex; align-items: center; gap: 4px; font-size: 11.5px; font-weight: 600; padding: 3px 9px; border-radius: 99px; border: 1px solid var(--line); white-space: nowrap; }',
      '.scai-status.staff { background: rgba(43,146,112,0.12); border-color: rgba(43,146,112,0.35); color: var(--ok); }',
      '.scai-status.unknown { background: rgba(168,128,42,0.12); border-color: rgba(168,128,42,0.38); color: var(--warn); }',
      '.scai-status.alert { background: rgba(192,75,56,0.12); border-color: rgba(192,75,56,0.38); color: var(--danger); }',
      '.scai-drawer { border-radius: 14px; border: 1px solid var(--accent-line); background: var(--panel); padding: 14px 16px; display: flex; flex-direction: column; gap: 10px; box-shadow: var(--card-shadow); }',
      '.scai-code { margin: 0; padding: 11px 12px; border-radius: 10px; background: var(--panel-2); color: var(--text); border: 1px solid var(--line-2); font-family: "IBM Plex Mono", monospace; font-size: 11.5px; line-height: 1.5; overflow-x: auto; }',
      '.scai-empty { border: 1px dashed var(--line-2); border-radius: 12px; padding: 28px 18px; text-align: center; background: var(--panel-2); display: flex; flex-direction: column; align-items: center; gap: 8px; }',
      '.scai-modal-bg { position: fixed; inset: 0; z-index: 9999; background: rgba(15,23,42,0.58); backdrop-filter: blur(4px); display: flex; align-items: center; justify-content: center; padding: 18px; }',
      '.scai-modal { width: min(1040px, 100%); max-height: 92vh; overflow: auto; border-radius: 16px; border: 1px solid var(--line-2); background: var(--panel); color: var(--text); box-shadow: 0 20px 50px rgba(15,23,42,0.22); padding: 18px 20px; display: flex; flex-direction: column; gap: 13px; }',
      '.scai-live-grid { display: grid; grid-template-columns: minmax(0, 1.28fr) minmax(320px, 1fr); gap: 14px; align-items: start; }',
      '.scai-live-screen { position: relative; width: 100%; min-width: 0; max-width: 100%; aspect-ratio: 16/9; border-radius: 12px; overflow: hidden; contain: layout paint; border: 1px solid var(--line-2); background: #0f172a; cursor: pointer; display: flex; align-items: center; justify-content: center; }',
      '.scai-live-screen img { width: 100%; height: 100%; object-fit: contain; display: block; background: #0f172a; }',
      '.scai-live-empty { display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 9px; text-align: center; padding: 18px 20px; color: var(--muted); background: var(--panel-2); width: 100%; height: 100%; font-size: 12.5px; }',
      '.scai-live-steps { display: flex; flex-wrap: wrap; justify-content: center; gap: 6px; margin-top: 2px; }',
      '.scai-live-step { font-size: 11px; color: var(--text); background: var(--panel); border: 1px solid var(--line); border-radius: 99px; padding: 3px 9px; font-weight: 500; }',
      '.scai-live-top { position: absolute; top: 8px; left: 8px; right: 8px; display: flex; align-items: center; justify-content: space-between; gap: 6px; pointer-events: none; flex-wrap: wrap; }',
      '.scai-live-pill { display: inline-flex; align-items: center; gap: 5px; font-size: 11px; font-weight: 700; padding: 3px 9px; border-radius: 99px; background: rgba(15,23,42,0.78); color: #f8fafc; backdrop-filter: blur(4px); font-family: "IBM Plex Mono", monospace; font-variant-numeric: tabular-nums; }',
      '.scai-live-pill.ok { background: rgba(15,138,153,0.88); }',
      '.scai-remote-box { min-width: 0; border-radius: 13px; border: 1px solid var(--line); background: var(--panel-2); padding: 13px 14px; display: flex; flex-direction: column; gap: 10px; justify-content: space-between; }',
      '.scai-step-head { display: flex; align-items: center; gap: 7px; font-size: 12px; font-weight: 700; color: var(--text); }',
      '.scai-step-num { width: 20px; height: 20px; border-radius: 99px; background: var(--accent-soft); border: 1px solid var(--accent-line); color: var(--accent); font-size: 11px; font-weight: 700; display: inline-flex; align-items: center; justify-content: center; flex-shrink: 0; font-family: "IBM Plex Mono", monospace; }',
      '.scai-remote-pills { display: flex; flex-wrap: wrap; gap: 6px; }',
      '.scai-remote-pill { min-height: 30px; padding: 0 10px; border-radius: 8px; border: 1px solid var(--line-2); background: var(--panel); color: var(--text); cursor: pointer; font-size: 12px; font-weight: 500; transition: all 130ms ease; }',
      '.scai-remote-pill:hover { border-color: var(--accent); color: var(--accent); }',
      '.scai-remote-pill.active { background: var(--accent-soft); border-color: var(--accent-line); color: var(--accent); font-weight: 700; }',
      '.scai-shift-pills { display: flex; flex-wrap: wrap; gap: 5px; margin-top: 6px; }',
      '.scai-shift-pill { min-height: 24px; padding: 0 8px; border-radius: 6px; border: 1px solid var(--line-2); background: var(--panel); color: var(--muted); cursor: pointer; font-size: 11px; font-weight: 500; transition: all 120ms ease; }',
      '.scai-shift-pill:hover { border-color: var(--accent); color: var(--accent); }',
      '.scai-shift-pill.active { background: var(--accent-soft); border-color: var(--accent-line); color: var(--accent); font-weight: 700; }',
      '.scai-route-pill { display: inline-flex; align-items: center; flex-wrap: wrap; gap: 6px; padding: 5px 10px; border-radius: 9px; background: var(--panel-2); border: 1px solid var(--line); font-size: 11.5px; color: var(--text); font-weight: 600; }',
      '.scai-proof-row { display: flex; flex-wrap: wrap; gap: 6px; }',
      '.scai-proof-pill { display: inline-flex; align-items: center; gap: 4px; padding: 3px 9px; border-radius: 99px; font-size: 11px; font-weight: 600; border: 1px solid var(--line-2); background: var(--panel-2); color: var(--text); }',
      '.scai-proof-pill.ok { background: rgba(43,146,112,0.10); border-color: rgba(43,146,112,0.35); color: var(--ok); }',
      '.scai-proof-pill.info { background: var(--accent-soft); border-color: var(--accent-line); color: var(--accent); }',
      '.scai-proof-pill.warn { background: rgba(168,128,42,0.12); border-color: rgba(168,128,42,0.38); color: var(--warn); }',
      '.scai-relay-bar { margin-top: 10px; padding: 9px 12px; border-radius: 11px; border: 1px solid var(--accent-line); background: var(--panel-2); display: flex; flex-wrap: wrap; align-items: center; gap: 7px; font-size: 11.5px; }',
      '.scai-relay-chip { display: inline-flex; align-items: center; gap: 5px; padding: 3px 9px; border-radius: 8px; background: var(--panel); border: 1px solid var(--line-2); color: var(--text); font-weight: 600; font-family: "IBM Plex Mono", monospace; font-size: 11px; }',
      '.scai-case-nav { display: inline-flex; align-items: center; gap: 5px; }',
      '.scai-live-col { display: flex; flex-direction: column; gap: 8px; min-width: 0; }',
      '.scai-scrub-bar { padding: 9px 11px; border-radius: 11px; border: 1px solid var(--line-2); background: var(--panel-2); display: flex; flex-direction: column; gap: 7px; font-variant-numeric: tabular-nums; }',
      '.scai-scrub-controls { display: flex; flex-wrap: wrap; align-items: center; gap: 5px; }',
      '.scai-scrub-btn { min-height: 27px; padding: 0 9px; border-radius: 7px; border: 1px solid var(--line-2); background: var(--panel); color: var(--text); font-size: 11.5px; font-weight: 600; cursor: pointer; }',
      '.scai-scrub-btn:hover:not(:disabled) { border-color: var(--accent); color: var(--accent); }',
      '.scai-scrub-btn:disabled { opacity: 0.45; cursor: not-allowed; }',
      '.scai-scrub-btn.active { background: var(--accent); border-color: var(--accent); color: #ffffff; }',
      '.scai-scrub-btn.live-back { background: rgba(192,75,56,0.12); border-color: rgba(192,75,56,0.4); color: var(--danger); }',
      '.scai-scrub-range { width: 100%; accent-color: var(--accent); cursor: pointer; margin: 0; }',
      '.scai-wall-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(205px, 1fr)); gap: 9px; }',
      '.scai-wall-card { border-radius: 11px; border: 1px solid var(--line-2); background: var(--panel); overflow: hidden; cursor: pointer; display: flex; flex-direction: column; }',
      '.scai-wall-card:hover { border-color: var(--accent); }',
      '.scai-wall-card.is-hot { border-color: var(--warn); box-shadow: 0 0 0 2px rgba(168,128,42,0.18); }',
      '.scai-wall-thumb { position: relative; aspect-ratio: 16 / 9; background: #0f172a; display: flex; align-items: center; justify-content: center; overflow: hidden; color: #94a3b8; font-size: 11px; }',
      '.scai-wall-thumb img { width: 100%; height: 100%; object-fit: cover; display: block; }',
      '.scai-wall-badge { position: absolute; top: 5px; left: 5px; padding: 2px 6px; border-radius: 6px; font-size: 10px; font-weight: 700; background: rgba(15,23,42,0.78); color: #f8fafc; }',
      '.scai-wall-badge.spd { left: auto; right: 5px; background: rgba(37,99,235,0.88); }',
      '.scai-wall-badge.car { left: auto; right: 5px; background: rgba(43,146,112,0.92); }',
      '.scai-wall-meta { padding: 6px 8px; display: flex; align-items: center; justify-content: space-between; gap: 6px; font-size: 11px; }',
      '.scai-audit-box { margin-top: 10px; padding: 9px 12px; border-radius: 11px; border: 1px solid var(--line-2); background: var(--panel-2); display: flex; flex-direction: column; gap: 6px; }',
      '.scai-audit-list { max-height: 185px; overflow-y: auto; display: flex; flex-direction: column; gap: 5px; }',
      '.scai-audit-row { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; padding: 5px 8px; border-radius: 8px; background: var(--panel); border: 1px solid var(--line); font-size: 11.5px; }',
      '.scai-node-panel { border-radius: 14px; border: 1px solid var(--accent-line); border-left: 4px solid var(--accent); background: var(--panel); box-shadow: var(--card-shadow); padding: 13px 16px; display: flex; flex-direction: column; gap: 10px; font-variant-numeric: tabular-nums; }',
      '.scai-node-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 9px; }',
      '.scai-node-card { border-radius: 10px; border: 1px solid var(--line); background: var(--panel-2); padding: 9px 11px; display: flex; flex-direction: column; gap: 3px; min-width: 0; }',
      '.scai-node-lbl { font-size: 11px; font-weight: 700; color: var(--muted); }',
      '.scai-node-val { font-size: 12.5px; font-weight: 700; color: var(--text); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }',
      '.scai-node-sub { font-size: 11px; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; font-family: "IBM Plex Mono", monospace; }',
      '.scai-node-logs { margin: 0; padding: 8px 10px; border-radius: 9px; background: #0f172a; color: #e2e8f0; font-family: "Consolas", "IBM Plex Mono", monospace; font-size: 11px; line-height: 1.48; height: 128px; overflow-y: auto; white-space: pre-wrap; word-break: break-word; }',
      '@media (max-width: 920px) { .scai-monitor-grid, .scai-live-grid { grid-template-columns: 1fr; } }',
      '@media (max-width: 620px) { .scai-monitor-screens { grid-template-columns: 1fr; } }'
    ].join('\n');
    var st = document.createElement('style');
    st.id = 'soc-cctv-ai-styles';
    st.textContent = css;
    document.head.appendChild(st);
  }

  function mount(container, opts) {
    if (!container) return null;
    ensureStyles();
    opts = opts || {};

    var apiBase = opts.apiBase || '/api/cctv-ai';
    var isAdmin = !!opts.isAdmin;
    var isRemoteConsole = !!opts.isRemoteConsole;
    var onFlash = typeof opts.onFlash === 'function' ? opts.onFlash : function () {};
    var getToken = typeof opts.getToken === 'function' ? opts.getToken : function () { return ''; };
    var onUnauthorized = typeof opts.onUnauthorized === 'function' ? opts.onUnauthorized : function () {};
    var onPinChanged = typeof opts.onPinChanged === 'function' ? opts.onPinChanged : function () {};

    var events = [];
    var agentStatus = null;
    var agentCommand = null;
    var liveFrame = null;
    var cmdSending = false;
    var lastCmdSentAt = 0;
    var lastKnownEventsFound = -1;
    var remoteMode = 'playback';
    var remoteSpeedMode = 'auto';
    var remoteMission = 'plate_person';
    var remoteTargetPlate = '';
    var remoteTargetColor = '';
    var remotePreset = 'all';
    var remoteCam = 'FD-OD-2-7';
    var remoteDate = new Date(Date.now() + 7 * 3600 * 1000).toISOString().slice(0, 10);
    var remoteStart = '06:00';
    var remoteEnd = '08:00';
    var monitorView = 'single';
    var camFrames = {};
    var timelineFrames = [];
    var aiDecisions = [];
    var runtimeControl = { speedMode: 'auto', paused: false, seekSeq: 0 };
    var cameraNode = null;
    var scrubSeq = null;
    var showAuditLog = true;
    var demoTick = 0;
    var liveLightbox = false;
    var demoMode = false;
    var loading = false;
    var apiError = '';
    var query = '';
    var activeCam = '';
    var activeTab = 'all';
    var activeDate = '';
    var showAgentDrawer = false;
    var showStaffDrawer = false;
    var staffText = '';
    var staffSaveTimer = null;
    var settingsLoading = false;
    var settingsSaving = false;
    var settingsMeta = null;
    var updateBusy = false;
    var updateInfo = null;
    var updateStatusMsg = '';
    var tunnelBusy = false;
    var tunnelPollTimer = null;
    var settingsDraft = {
      nvrIp: NVR_IP,
      rtspPort: 554,
      nvrUser: 'admin',
      nvrPass: '',
      hasNvrPass: false,
      playbackTzShiftHours: 0,
      retentionDays: 30,
      incomingOnly: true,
      previewIntervalSec: 1.0,
      pin: '',
      clearPin: false,
      hasPin: false,
      updateManifestUrl: '',
      tunnelToken: '',
      hasTunnelToken: false,
      clearTunnelToken: false,
      tunnelCustomUrl: '',
      brainSyncSourceUrl: '',
      brainSyncIntervalMin: 10
    };
    var brainVaultState = {
      lastSyncAt: 0,
      vehicles: 0,
      transitions: 0,
      baselines: 0,
      reports: 0,
      syncing: false,
      autoRestored: false,
      error: ''
    };
    var brainSyncTimer = null;
    var brainInitTimer = null;
    try { staffText = localStorage.getItem(STAFF_STORAGE_KEY) || ''; } catch (_) {}
    var editingId = '';
    var editDraft = { plate: '', staffName: '', note: '' };
    var selectedId = '';
    var lightboxEv = null;
    var storyboardEv = null;
    var roiModalOpen = false;
    var roiCamId = '';
    var roiDrawMode = 'exclude';
    var roiDraftPts = [];
    var cameraZones = {};
    var fpZones = [];
    var destroyed = false;
    var lastLiveSig = '';
    var lastStructSig = '';
    var connState = 'online';
    var connFailCount = 0;
    var disconnectedAt = 0;
    var lastSyncMeta = null;
    var lastHiddenAt = 0;
    var resyncInFlight = false;
    var syncBannerMsg = '';
    var syncBannerTone = '';
    var syncBannerTimer = null;

    function computeStructSig(ag, cmd, lf) {
      var hqHas = !!(ag && ag.huntQueue && ag.huntQueue.total > 0);
      return [
        ag ? ag.state : '',
        ag ? ag.mode : '',
        ag ? ag.eventsFound : '',
        cmd ? cmd.id : '',
        lf && lf.img ? 1 : 0,
        hqHas ? 1 : 0
      ].join('|');
    }

    function computeLiveSig(ag, lf, cmd) {
      return [
        computeStructSig(ag, cmd, lf),
        ag ? ag.frameSeq : '',
        ag ? ag.progressPct : '',
        ag ? ag.currentCam : '',
        ag ? ag.doneCams : '',
        ag ? ag.clipTime : '',
        ag ? ag.message : '',
        ag ? ag.currentSpeed : '',
        lf ? lf.capturedAt : ''
      ].join('|');
    }

    function swapImageSeamless(imgEl, nextSrc) {
      if (!imgEl || !nextSrc) return;
      if (imgEl.getAttribute('src') === nextSrc || imgEl.getAttribute('data-pending-src') === nextSrc) return;
      imgEl.setAttribute('data-pending-src', nextSrc);
      var pre = new Image();
      pre.onload = function () {
        if (!destroyed && imgEl.getAttribute('data-pending-src') === nextSrc) {
          imgEl.src = nextSrc;
        }
      };
      pre.onerror = function () {
        if (imgEl.getAttribute('data-pending-src') === nextSrc) {
          imgEl.removeAttribute('data-pending-src');
        }
      };
      pre.src = nextSrc;
    }

    function patchLiveDomInPlace(effAg, effLf, effCamFrames, effTimeline, effDecisions, effHuntQueue, effNode) {
      if (destroyed) return;
      var q = function (key) { return container.querySelector('[data-scai-live="' + key + '"]'); };
      var nodeObj = effNode || cameraNode;
      if (!isRemoteConsole && nodeObj) {
        var upEl = q('node-uptime');
        if (upEl) upEl.textContent = '⏱️ เปิดทำงานแล้ว ' + formatDurationThai(nodeObj.uptimeSec || 0);
        var jStEl = q('node-job-state');
        if (jStEl && effAg) {
          var stMap = { running: '● กำลังทำงาน', standby: '● สแตนด์บายพร้อมรับคำสั่ง', done: '✓ สแกนเสร็จสิ้น', error: '✕ แจ้งข้อผิดพลาด', installing: '⏳ กำลังติดตั้งไลบรารี' };
          jStEl.textContent = (stMap[effAg.state] || '● พร้อมทำงาน') + (effAg.mode ? (' (' + effAg.mode + ')') : '');
        }
        var jSubEl = q('node-job-sub');
        if (jSubEl && effAg) {
          var spdNow = Number(effAg.currentSpeed || 1);
          jSubEl.textContent = (effAg.currentCam || 'รอกล้อง') + ' · ' + (effAg.speedMode === 'auto' ? 'AI ' : '') + 'x' + spdNow + (effAg.clipTime ? (' · ' + effAg.clipTime) : '');
        }
        var tStEl = q('node-tun-state');
        if (tStEl) {
          var rmNow = nodeObj.remoteMonitor || null;
          var tunTxt = nodeObj.tunnelState === 'online' ? '● ออนไลน์พร้อมรับเครื่องหลัก'
            : (nodeObj.tunnelState === 'starting' || nodeObj.tunnelState === 'installing' ? '⏳ กำลังเปิดอุโมงค์…'
              : (nodeObj.tunnelState === 'error' ? ('✕ ' + (nodeObj.tunnelError || 'เชื่อมต่อไม่สำเร็จ')) : 'ปิดอยู่ (LAN เท่านั้น)'));
          tStEl.textContent = tunTxt;
          tStEl.style.color = nodeObj.tunnelState === 'online' ? 'var(--ok)' : 'var(--text)';
          var rmEl = q('node-remote-state');
          if (rmEl) {
            if (rmNow && rmNow.connected) {
              rmEl.textContent = '🖥️ เครื่องคอนโทรลหลัก: เชื่อมต่ออยู่ (ซิงก์สด)';
              rmEl.style.color = 'var(--ok)';
            } else if (rmNow && rmNow.seenEver) {
              rmEl.textContent = '🟡 คอนโทรลหลักขาดการเชื่อมต่อ (' + (rmNow.agoSec || 0) + ' วิ) — รอซิงก์';
              rmEl.style.color = 'var(--warn)';
            } else {
              rmEl.textContent = '⚪ คอนโทรลหลักยังไม่เชื่อมต่อ (เก็บข้อมูลรอซิงก์)';
              rmEl.style.color = 'var(--muted)';
            }
          }
        }
        var tUrlEl = q('node-tun-url');
        if (tUrlEl) tUrlEl.textContent = nodeObj.tunnelUrl || ('LAN: ' + (nodeObj.lanUrl || ''));
        var nStEl = q('node-nvr-state');
        if (nStEl) nStEl.textContent = 'NVR6 ' + (nodeObj.nvrIp || NVR_IP) + ':' + (nodeObj.rtspPort || 554);
        var nSubEl = q('node-nvr-sub');
        if (nSubEl) nSubEl.textContent = (nodeObj.hasNvrPass ? '✓ ตั้งรหัส NVR แล้ว (สำรองถาวร)' : '⚠️ ยังไม่ตั้งรหัส NVR');
        var pStEl = q('node-perf-state');
        if (pStEl && effAg) {
          var ptot = effAg.totalCams || ((CAMERAS && CAMERAS.length) || 36);
          var pdone = Math.min(ptot, Number(effAg.doneCams) || 0);
          var ppct = Number(effAg.progressPct) > 0 ? Math.min(100, Number(effAg.progressPct)) : (effAg.state === 'done' ? 100 : Math.round((pdone / Math.max(1, ptot)) * 100));
          pStEl.textContent = pdone + '/' + ptot + ' กล้อง (' + ppct + '%) · พบ ' + (effAg.eventsFound || 0) + ' เคส';
        }
        var pSubEl = q('node-perf-sub');
        if (pSubEl && effAg) {
          var hqTxt = (effHuntQueue && effHuntQueue.total > 0) ? (' · คิว ' + effHuntQueue.captured + '/' + effHuntQueue.total + ' คัน') : '';
          var cpuTxt = (effAg.cpuPct > 0 || effAg.speedCap < 16) ? (' · 🌡️ CPU ' + Math.round(effAg.cpuPct || 0) + '% (≤x' + (effAg.speedCap || 16) + ')') : '';
          var dedupTxt = effAg.dedupSkipped > 0 ? (' · 🛡️ กันซ้ำ ' + effAg.dedupSkipped) : '';
          var vaObj = effAg.verifyAudit;
          var vaTxt = (vaObj && vaObj.summary) ? (' · ' + vaObj.summary) : '';
          pSubEl.textContent = (effAg.device || 'Local') + cpuTxt + dedupTxt + hqTxt + vaTxt + (effAg.frameSeq ? (' · เฟรม #' + effAg.frameSeq) : '');
        }
        var logEl = q('node-logs');
        if (logEl && Array.isArray(nodeObj.recentLogs)) {
          var logTxt = nodeObj.recentLogs.length ? nodeObj.recentLogs.join('\n') : 'สแตนด์บายพร้อมรับคำสั่งจากเครื่องหลักหรือหน้าเว็บนี้…';
          if (logEl.textContent !== logTxt) {
            var nearBottom = (logEl.scrollHeight - logEl.scrollTop - logEl.clientHeight) < 28;
            logEl.textContent = logTxt;
            if (nearBottom) logEl.scrollTop = logEl.scrollHeight;
          }
        }
      }
      if (effAg) {
        var total = effAg.totalCams || ((CAMERAS && CAMERAS.length) || 36);
        var done = Math.min(total, Number(effAg.doneCams) || 0);
        var pct = Number(effAg.progressPct) > 0 ? Math.min(100, Number(effAg.progressPct)) : (effAg.state === 'done' ? 100 : (total > 0 ? Math.round((done / total) * 100) : 0));
        var camEl = q('status-cam');
        if (camEl) {
          camEl.textContent = effAg.currentCam ? ('กล้อง: ' + effAg.currentCam) : '';
          camEl.style.display = effAg.currentCam ? 'inline-block' : 'none';
        }
        var pctEl = q('status-cam-pct');
        if (pctEl) pctEl.innerHTML = '<b style="color:var(--text);">' + done + '/' + total + '</b> กล้อง · <b style="color:var(--accent);">' + pct + '%</b>';
        var fillEl = q('status-prog-fill');
        if (fillEl) fillEl.style.width = pct + '%';
        var clipEl = q('status-clip-time');
        if (clipEl) {
          var eyesCnt = Array.isArray(effAg.activeEyes) ? effAg.activeEyes.length : 0;
          if (effAg.masterClock) {
            clipEl.textContent = '🕐 นาฬิกากลางพร้อมกัน: ' + effAg.masterClock + ' น.' + (eyesCnt > 0 ? (' (มองพร้อมกัน ' + eyesCnt + ' ตา)') : '');
          } else {
            clipEl.textContent = effAg.clipTime ? ('🕒 คลิป ' + effAg.clipTime + ' น.') : '';
          }
        }
        var elapEl = q('status-elapsed');
        var elapSec = (effAg.startedAt && effAg.state === 'running') ? Math.max(0, Math.round((Date.now() - Number(effAg.startedAt)) / 1000)) : 0;
        if (elapEl) {
          var cTxt = (effAg.cpuPct > 0 || effAg.speedCap < 16) ? (' · 🌡️ CPU ' + Math.round(effAg.cpuPct || 0) + '% (≤x' + (effAg.speedCap || 16) + ')') : '';
          var dTxt = effAg.dedupSkipped > 0 ? (' · 🛡️ กันซ้ำ ' + effAg.dedupSkipped) : '';
          elapEl.textContent = (elapSec > 0 ? ('⏱️ ทำไปแล้ว: ' + formatDurationThai(elapSec)) : '') + cTxt + dTxt;
        }
        var etaEl = q('status-eta');
        if (etaEl) {
          var etaSec = typeof effAg.etaSec === 'number' ? effAg.etaSec : -1;
          var etaTxt = effAg.state === 'done' ? '✓ งานจบสมบูรณ์แล้ว'
            : (effAg.state === 'running' ? (etaSec > 0 ? ('⏳ เหลืออีก ~' + formatDurationThai(etaSec) + ' (จบ ~' + formatTime(Date.now() + etaSec * 1000).slice(0, 5) + ' น.)') : '⏳ กำลังคำนวณเวลาคงเหลือ…') : '');
          etaEl.textContent = etaTxt;
        }
        var msgEl = q('status-msg');
        if (msgEl && effAg.message) msgEl.textContent = '▸ ' + effAg.message;
        var vaEl = q('verify-audit');
        if (vaEl) {
          var va = effAg.verifyAudit;
          if (va && va.summary) {
            vaEl.textContent = va.summary;
            vaEl.style.display = 'block';
            vaEl.style.color = va.state === 'running' ? 'var(--warn)' : 'var(--ok)';
          } else {
            vaEl.textContent = '';
            vaEl.style.display = 'none';
          }
        }
      }

      var wallCntEl = q('wall-count');
      if (wallCntEl && effCamFrames) wallCntEl.textContent = Object.keys(effCamFrames).length + '/' + ((CAMERAS && CAMERAS.length) || 36);

      if (monitorView === 'grid' && effCamFrames) {
        Object.keys(effCamFrames).forEach(function (cid) {
          var cf = effCamFrames[cid];
          if (!cf) return;
          var imgEl = container.querySelector('[data-scai-wall-img="' + cid + '"]');
          if (imgEl && cf.img) {
            swapImageSeamless(imgEl, cf.img);
          } else if (cf.img) {
            var thumbEl = container.querySelector('[data-scai-wall-thumb="' + cid + '"]');
            if (thumbEl) {
              var ph = thumbEl.querySelector('[data-scai-wall-ph]');
              if (ph) {
                var newImg = document.createElement('img');
                newImg.setAttribute('data-scai-wall-img', cid);
                newImg.alt = cid;
                newImg.src = cf.img;
                ph.replaceWith(newImg);
              }
            }
          }
          var bEl = q('wall-badge-' + cid);
          if (bEl) {
            var hot = !!(cf.cars > 0 || cf.persons > 0);
            bEl.className = 'scai-wall-badge ' + (hot ? 'car' : 'spd');
            bEl.textContent = hot ? ('🚗 ' + cf.cars + ' · x1') : ('⚡ x' + (Number(cf.speed) || 1));
            bEl.style.display = 'inline-block';
          }
          var tEl = q('wall-time-' + cid);
          if (tEl && cf.clipTime) tEl.textContent = cf.clipTime;
        });
      } else if (monitorView === 'single' && scrubSeq === null && effLf && effLf.img) {
        var liveImgEl = container.querySelector('[data-scai="live-img"]');
        if (liveImgEl) swapImageSeamless(liveImgEl, effLf.img);
        var camPillEl = q('live-cam-pill');
        if (camPillEl) {
          var seqTag = ((effLf.frameSeq || effLf.seq) > 0) ? (' #' + (effLf.frameSeq || effLf.seq)) : '';
          camPillEl.textContent = '● ' + (demoMode ? 'จำลองสด' : 'LIVE') + seqTag + ' · ' + (effLf.cam || 'NVR6');
        }
        var spdPillEl = container.querySelector('[data-scai="live-speed-pill"]');
        if (spdPillEl) {
          var sp = Number(effLf.speed || effLf.currentSpeed || (effAg && effAg.currentSpeed) || 1);
          var sm = effLf.speedMode || (effAg && effAg.speedMode) || remoteSpeedMode || 'auto';
          var pzd = !!(runtimeControl && runtimeControl.paused);
          var spTxt = pzd ? '⏸ พักอยู่' : ((sm === 'auto' ? '🤖 AI ' : '⚡ ') + (sp > 1 ? ('กรอ x' + sp) : 'ชะลอ x1'));
          spdPillEl.textContent = spTxt + ' · 🚗 ' + (effLf.cars || 0) + ' · 🚶 ' + (effLf.persons || 0);
        }
        var liveMetaEl = container.querySelector('[data-scai="live-meta"]');
        if (liveMetaEl) {
          var etaP = (effLf.etaSec > 0) ? (' · เหลือ ~' + formatDurationThai(effLf.etaSec)) : '';
          var pctP = (effLf.progressPct > 0) ? (' · ' + effLf.progressPct + '%') : '';
          liveMetaEl.textContent = '🕒 ' + (effLf.clipTime ? ('คลิป ' + effLf.clipTime + ' น.') : (formatTime(effLf.capturedAt) + ' น.')) + pctP + etaP;
        }
        var rngEl = container.querySelector('[data-scai="scrub-range"]');
        if (rngEl && Array.isArray(effTimeline) && effTimeline.length > 0) {
          rngEl.max = String(effTimeline.length - 1);
          rngEl.value = String(effTimeline.length - 1);
          var infoEl = q('scrub-info');
          var lastF = effTimeline[effTimeline.length - 1];
          if (infoEl && lastF) {
            infoEl.innerHTML = '<span>เฟรม <b>' + effTimeline.length + '/' + effTimeline.length + '</b> · ' + escapeHtml(lastF.cam || '') + ' · <b>' + escapeHtml(lastF.clipTime || '') + '</b></span>'
              + '<span style="color:var(--accent);font-weight:600;">' + escapeHtml(lastF.aiReason || ('สปีด x' + (lastF.speed || 1))) + '</span>';
          }
        }
      }

      if (effHuntQueue && effHuntQueue.total > 0) {
        var hHead = q('hunt-head');
        if (hHead) hHead.textContent = '🎯 คิวไล่จับทีละคัน (ดักป้าย→เจาะลานจอด ' + effHuntQueue.captured + '/' + effHuntQueue.total + ' คัน):';
        var hPills = q('hunt-pills');
        if (hPills) {
          hPills.innerHTML = (effHuntQueue.items || []).slice(0, 8).map(function (it, idx) {
            var icon = it.status === 'captured' ? '✓' : (it.status === 'hunting' ? '⏪ กำลังไล่จับ' : (it.status === 'missed' ? '–' : '⏳ รอคิว'));
            var cls = it.status === 'captured' ? 'ok' : (it.status === 'hunting' ? 'warn' : 'info');
            return '<span class="scai-proof-pill ' + cls + '">#' + (idx + 1) + ' ' + escapeHtml(it.plate) + ' (' + escapeHtml(it.entryTime || it.entryCam) + ') · ' + icon + (it.parkCam ? (' ' + escapeHtml(it.parkCam)) : '') + '</span>';
          }).join('');
        }
      }

      if (Array.isArray(effDecisions)) {
        var aCnt = q('audit-count');
        if (aCnt) aCnt.textContent = String(effDecisions.length);
        var aList = q('audit-list');
        if (aList && effDecisions.length > 0 && Number(aList.getAttribute('data-count') || '0') !== effDecisions.length) {
          var prevTop = aList.scrollTop;
          aList.setAttribute('data-count', String(effDecisions.length));
          aList.innerHTML = effDecisions.slice().reverse().slice(0, 30).map(function (d) {
            var isSlow = d.action === 'rewind_slow' || d.action === 'slow_down' || d.speed === 1;
            var spdTag = (d.prevSpeed && d.prevSpeed !== d.speed) ? ('x' + d.prevSpeed + ' → x' + d.speed) : ('x' + (d.speed || 1));
            return '<div class="scai-audit-row">'
              + '<span style="font-family:monospace;font-weight:700;color:var(--text);">' + escapeHtml(d.time || '') + '</span>'
              + '<span class="scai-proof-pill ' + (isSlow ? 'ok' : 'info') + '">' + escapeHtml(spdTag) + '</span>'
              + '<span style="font-weight:600;color:var(--muted);">' + escapeHtml(d.cam || d.camId || '') + '</span>'
              + '<span style="flex:1;color:var(--text);">' + escapeHtml(d.reason || '') + '</span>'
              + (d.frameSeq > 0 ? '<button type="button" class="scai-scrub-btn" data-scai="audit-jump" data-seq="' + d.frameSeq + '">👁 ดูเฟรมนี้</button>' : '')
              + '</div>';
          }).join('');
          aList.scrollTop = prevTop;
          Array.prototype.forEach.call(aList.querySelectorAll('[data-scai="audit-jump"]'), function (b) {
            b.addEventListener('click', function () {
              var seq = parseInt(b.getAttribute('data-seq') || '0', 10);
              if (!seq) return;
              scrubSeq = seq;
              monitorView = 'single';
              render();
            });
          });
        }
      }
    }

    var hiddenImport = document.createElement('input');
    hiddenImport.type = 'file';
    hiddenImport.multiple = true;
    hiddenImport.accept = 'image/*,.csv,.json';
    hiddenImport.style.display = 'none';

    var hiddenUpdateZip = document.createElement('input');
    hiddenUpdateZip.type = 'file';
    hiddenUpdateZip.accept = '.zip';
    hiddenUpdateZip.style.display = 'none';
    hiddenUpdateZip.addEventListener('change', function () {
      var f = hiddenUpdateZip.files && hiddenUpdateZip.files[0];
      hiddenUpdateZip.value = '';
      if (f) uploadUpdateZip(f);
    });

    function getAuthHeaders() {
      var headers = {
        'Content-Type': 'application/json',
        'X-SOC-Client': isRemoteConsole ? 'remote' : 'camera'
      };
      var tok = getToken();
      if (tok) headers['X-SOC-Token'] = tok;
      return headers;
    }

    function computeSyncPill() {
      if (demoMode) return { text: '🧪 โหมดพรีวิว (จำลอง)', color: 'var(--warn)', bg: 'rgba(168,128,42,0.10)', bd: 'rgba(168,128,42,0.35)' };
      if (isRemoteConsole) {
        if (connState === 'offline') return { text: '🔴 ขาดการเชื่อมต่อ (รอซิงก์)', color: 'var(--danger)', bg: 'rgba(192,75,56,0.10)', bd: 'rgba(192,75,56,0.35)' };
        if (connState === 'reconnecting') return { text: '🟡 กำลังเชื่อมต่อใหม่…', color: 'var(--warn)', bg: 'rgba(168,128,42,0.10)', bd: 'rgba(168,128,42,0.35)' };
        return { text: '🟢 ซิงก์สดกับเครื่องกล้อง', color: 'var(--ok)', bg: 'rgba(43,146,112,0.10)', bd: 'rgba(43,146,112,0.35)' };
      }
      var rm = cameraNode && cameraNode.remoteMonitor;
      if (rm && rm.connected) return { text: '🖥️ คอนโทรลหลักออนไลน์ (ซิงก์สด)', color: 'var(--ok)', bg: 'rgba(43,146,112,0.10)', bd: 'rgba(43,146,112,0.35)' };
      return { text: '📹 ทำงานอัตโนมัติ (รอคอนโทรลซิงก์)', color: 'var(--muted)', bg: 'var(--panel-2)', bd: 'var(--line-2)' };
    }

    function updateConnBannerInPlace() {
      if (destroyed) return;
      var pillEl = container.querySelector('[data-scai-live="sync-pill"]');
      if (pillEl) {
        var sp = computeSyncPill();
        pillEl.textContent = sp.text;
        pillEl.style.color = sp.color;
        pillEl.style.background = sp.bg;
        pillEl.style.borderColor = sp.bd;
      }
      var bannerEl = container.querySelector('[data-scai-live="conn-banner"]');
      if (!bannerEl) return;
      if (connState === 'offline' || connState === 'reconnecting') {
        var waitSec = disconnectedAt ? Math.max(1, Math.round((Date.now() - disconnectedAt) / 1000)) : 0;
        bannerEl.style.display = 'block';
        bannerEl.style.borderColor = connState === 'offline' ? 'rgba(192,75,56,0.45)' : 'rgba(168,128,42,0.45)';
        bannerEl.style.background = connState === 'offline' ? 'rgba(192,75,56,0.09)' : 'rgba(168,128,42,0.10)';
        bannerEl.style.color = connState === 'offline' ? 'var(--danger)' : 'var(--warn)';
        bannerEl.textContent = '⚠️ ขาดการเชื่อมต่อกับเครื่องกล้อง (' + (waitSec ? waitSec + ' วิ · ' : '') + 'กำลังต่อใหม่อัตโนมัติทุก 3 วิ) — เครื่องกล้องยังทำงานต่อและเก็บข้อมูลรอซิงก์กลับมาให้ทันทีเมื่อเชื่อมต่อได้';
      } else if (syncBannerMsg) {
        bannerEl.style.display = 'block';
        bannerEl.style.borderColor = syncBannerTone === 'ok' ? 'rgba(43,146,112,0.45)' : 'rgba(15,138,153,0.4)';
        bannerEl.style.background = syncBannerTone === 'ok' ? 'rgba(43,146,112,0.10)' : 'var(--accent-soft)';
        bannerEl.style.color = syncBannerTone === 'ok' ? 'var(--ok)' : 'var(--accent)';
        bannerEl.textContent = syncBannerMsg;
      } else {
        bannerEl.style.display = 'none';
      }
    }

    async function resyncAllFromCamera(reason) {
      if (destroyed || demoMode || resyncInFlight) return;
      resyncInFlight = true;
      var prevCount = events.length;
      try {
        await loadEvents(true);
        if (destroyed) return;
        await loadStaffFromServer();
        if (destroyed) return;
        var delta = Math.max(0, events.length - prevCount);
        syncBannerTone = 'ok';
        syncBannerMsg = '✓ กลับมาเชื่อมต่อและซิงก์ข้อมูลจากเครื่องกล้องครบแล้ว (' + events.length + ' เคส' + (delta > 0 ? ' · เพิ่มระหว่างออฟไลน์ +' + delta + ' เคส' : '') + ')';
        onFlash(syncBannerMsg);
        clearTimeout(syncBannerTimer);
        syncBannerTimer = setTimeout(function () {
          syncBannerMsg = '';
          updateConnBannerInPlace();
        }, 6000);
        updateConnBannerInPlace();
      } catch (_) {
      } finally {
        resyncInFlight = false;
      }
    }

    async function fetchJson(url, fetchOpts) {
      var o = Object.assign({ headers: getAuthHeaders() }, fetchOpts || {});
      var res = await fetch(url, o);
      var data = await res.json().catch(function () { return null; });
      if (res.status === 401) {
        onUnauthorized();
        throw new Error((data && data.error) || 'ต้องใส่รหัส PIN ก่อนเข้าใช้งาน');
      }
      if (!res.ok || !data) throw new Error((data && data.error) || ('HTTP ' + res.status));
      return data;
    }

    async function callApi(payload) {
      return fetchJson(apiBase, { method: 'POST', body: JSON.stringify(payload) });
    }

    async function loadStaffFromServer() {
      try {
        var data = await fetchJson('/api/staff', { method: 'GET' });
        if (destroyed) return;
        if (data && typeof data.staffText === 'string') {
          if (data.staffText.trim()) {
            staffText = data.staffText;
            try { localStorage.setItem(STAFF_STORAGE_KEY, staffText); } catch (_) {}
          } else if (staffText.trim()) {
            fetchJson('/api/staff', { method: 'POST', body: JSON.stringify({ staffText: staffText }) }).catch(function () {});
          }
          render();
        }
      } catch (_) {}
    }

    async function loadSettingsFromServer(checkEnv) {
      settingsLoading = true;
      render();
      try {
        var data = await fetchJson('/api/settings' + (checkEnv ? '?check_env=1' : ''), { method: 'GET' });
        if (destroyed) return;
        settingsMeta = data;
        var s = (data && data.settings) || {};
        settingsDraft = {
          nvrIp: s.nvrIp || NVR_IP,
          rtspPort: s.rtspPort || 554,
          nvrUser: s.nvrUser || 'admin',
          nvrPass: '',
          hasNvrPass: !!s.hasNvrPass,
          playbackTzShiftHours: Number(s.playbackTzShiftHours) || 0,
          retentionDays: Number(s.retentionDays) || 30,
          previewIntervalSec: Number(s.previewIntervalSec) || 1.0,
          pin: '',
          clearPin: false,
          hasPin: !!s.hasPin,
          updateManifestUrl: s.updateManifestUrl || '',
          tunnelToken: '',
          hasTunnelToken: !!s.hasTunnelToken,
          clearTunnelToken: false,
          tunnelCustomUrl: s.tunnelCustomUrl || '',
          incomingOnly: s.incomingOnly !== false,
          brainSyncSourceUrl: s.brainSyncSourceUrl || '',
          brainSyncIntervalMin: Number(s.brainSyncIntervalMin) || 10
        };
        if (settingsDraft.nvrIp) NVR_IP = settingsDraft.nvrIp;
        scheduleTunnelPoll();
      } catch (err) {
        onFlash('โหลดการตั้งค่าไม่สำเร็จ: ' + (err && err.message ? err.message : 'error'));
      } finally {
        settingsLoading = false;
        if (!destroyed) render();
      }
    }

    /* ---- Control PC IndexedDB Brain Vault (auto-sync every 10 min) ---- */
    function openBrainVaultDb() {
      return new Promise(function (resolve, reject) {
        if (typeof indexedDB === 'undefined') { reject(new Error('เบราว์เซอร์ไม่รองรับ IndexedDB')); return; }
        var req = indexedDB.open('soc_vision_brain_vault', 1);
        req.onupgradeneeded = function (e) {
          var db = e.target.result;
          if (!db.objectStoreNames.contains('vault')) db.createObjectStore('vault');
        };
        req.onsuccess = function (e) { resolve(e.target.result); };
        req.onerror = function (e) { reject(e.target.error || new Error('open vault failed')); };
      });
    }
    function brainVaultGet() {
      return openBrainVaultDb().then(function (db) {
        return new Promise(function (resolve) {
          try {
            var tx = db.transaction('vault', 'readonly');
            var req = tx.objectStore('vault').get('latest');
            req.onsuccess = function () { db.close(); resolve(req.result || null); };
            req.onerror = function () { db.close(); resolve(null); };
          } catch (_) { db.close(); resolve(null); }
        });
      }).catch(function () { return null; });
    }
    function brainVaultPut(snapshot) {
      return openBrainVaultDb().then(function (db) {
        return new Promise(function (resolve, reject) {
          try {
            var tx = db.transaction('vault', 'readwrite');
            tx.objectStore('vault').put(snapshot, 'latest');
            tx.oncomplete = function () { db.close(); resolve(true); };
            tx.onerror = function (e) { db.close(); reject(e.target.error || new Error('save vault failed')); };
          } catch (err) { db.close(); reject(err); }
        });
      });
    }
    function _brainCounts(snap) {
      var st = (snap && snap.stats) || {};
      return {
        vehicles: Number(st.vehicles) || (Array.isArray(snap && snap.vehicles) ? snap.vehicles.length : 0),
        transitions: Number(st.transitions) || ((snap && snap.intelligence && Array.isArray(snap.intelligence.transitions)) ? snap.intelligence.transitions.length : 0),
        baselines: Number(st.baselines) || ((snap && snap.intelligence && Array.isArray(snap.intelligence.baselines)) ? snap.intelligence.baselines.length : 0),
        reports: Number(st.reports) || ((snap && snap.intelligence && Array.isArray(snap.intelligence.reports)) ? snap.intelligence.reports.length : 0)
      };
    }
    async function syncBrainToControlVault(manual) {
      if (demoMode || brainVaultState.syncing) return;
      brainVaultState.syncing = true;
      brainVaultState.error = '';
      if (manual) render();
      try {
        var hdrs = { 'X-SOC-Client': isRemoteConsole ? 'remote' : 'local' };
        var tok = getToken();
        if (tok) hdrs['X-SOC-Token'] = tok;
        var resp = await fetch('/api/brain/export', { headers: hdrs, cache: 'no-store' });
        if (!resp.ok) throw new Error('HTTP ' + resp.status);
        var snap = await resp.json();
        var cur = _brainCounts(snap);
        var saved = await brainVaultGet();
        var sav = _brainCounts(saved);
        var camEmpty = (cur.vehicles === 0 && cur.transitions === 0 && cur.baselines === 0);
        var vaultHasData = (sav.vehicles > 0 || sav.transitions > 0 || sav.baselines > 0);
        if (camEmpty && vaultHasData && saved) {
          var rh = Object.assign({ 'Content-Type': 'application/json' }, hdrs);
          var rr = await fetch('/api/brain/import', { method: 'POST', headers: rh, body: JSON.stringify(saved) });
          if (rr.ok) {
            brainVaultState.autoRestored = true;
            brainVaultState.vehicles = sav.vehicles;
            brainVaultState.transitions = sav.transitions;
            brainVaultState.baselines = sav.baselines;
            brainVaultState.reports = sav.reports;
            brainVaultState.lastSyncAt = Date.now();
            onFlash('✓ เครื่องกล้องว่าง → กู้คืนสมอง AI จากเครื่องคอนโทรลอัตโนมัติ (รถ ' + sav.vehicles + ' · ผัง ' + sav.transitions + ')');
            return;
          }
        }
        await brainVaultPut(snap);
        brainVaultState.autoRestored = false;
        brainVaultState.vehicles = cur.vehicles;
        brainVaultState.transitions = cur.transitions;
        brainVaultState.baselines = cur.baselines;
        brainVaultState.reports = cur.reports;
        brainVaultState.lastSyncAt = Date.now();
        if (manual) onFlash('✓ ซิงก์สมอง AI เก็บไว้ที่เครื่องคอนโทรลแล้ว (รถ ' + cur.vehicles + ' · ผัง ' + cur.transitions + ' · Baseline ' + cur.baselines + ')');
      } catch (err) {
        brainVaultState.error = (err && err.message) ? err.message : 'sync error';
        if (manual) onFlash('ซิงก์สมอง AI ไม่สำเร็จ: ' + brainVaultState.error);
      } finally {
        brainVaultState.syncing = false;
        if (manual && !destroyed) render();
      }
    }
    async function restoreBrainToCamera() {
      if (demoMode || brainVaultState.syncing) return;
      var saved = await brainVaultGet();
      if (!saved) { onFlash('ยังไม่มีข้อมูลสมอง AI ในเครื่องคอนโทรล — กดซิงก์ก่อน'); return; }
      brainVaultState.syncing = true;
      render();
      try {
        var hdrs = { 'Content-Type': 'application/json', 'X-SOC-Client': isRemoteConsole ? 'remote' : 'local' };
        var tok = getToken();
        if (tok) hdrs['X-SOC-Token'] = tok;
        var resp = await fetch('/api/brain/import', { method: 'POST', headers: hdrs, body: JSON.stringify(saved) });
        var data = await resp.json();
        if (!resp.ok || !data.ok) throw new Error((data && data.error) || ('HTTP ' + resp.status));
        var vTot = (data.vehicles && data.vehicles.total) || 0;
        onFlash('✓ ส่งสมอง AI กลับไปรวมที่เครื่องกล้องแล้ว (รถ ' + vTot + ' คัน)');
      } catch (err) {
        onFlash('ส่งสมอง AI กลับเครื่องกล้องไม่สำเร็จ: ' + (err && err.message ? err.message : 'error'));
      } finally {
        brainVaultState.syncing = false;
        if (!destroyed) render();
      }
    }
    async function downloadBrainJson() {
      var saved = await brainVaultGet();
      if (!saved && !demoMode) {
        await syncBrainToControlVault(false);
        saved = await brainVaultGet();
      }
      if (!saved) { onFlash('ยังไม่มีข้อมูลสมอง AI สำหรับสำรองไฟล์'); return; }
      var d = new Date();
      var stamp = d.getFullYear() + String(d.getMonth() + 1).padStart(2, '0') + String(d.getDate()).padStart(2, '0') + '-' + String(d.getHours()).padStart(2, '0') + String(d.getMinutes()).padStart(2, '0');
      var blob = new Blob([JSON.stringify(saved, null, 2)], { type: 'application/json' });
      var url = URL.createObjectURL(blob);
      var a = document.createElement('a');
      a.href = url;
      a.download = 'soc-vision-brain-' + stamp + '.json';
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
      onFlash('✓ ดาวน์โหลดไฟล์สำรองสมอง AI แล้ว');
    }

    async function saveSettingsToServer() {
      if (settingsSaving) return;
      settingsSaving = true;
      render();
      try {
        var payload = {
          nvrIp: String(settingsDraft.nvrIp || '').trim(),
          rtspPort: Number(settingsDraft.rtspPort) || 554,
          nvrUser: String(settingsDraft.nvrUser || '').trim(),
          playbackTzShiftHours: Number(settingsDraft.playbackTzShiftHours) || 0,
          retentionDays: Number(settingsDraft.retentionDays) || 30,
          previewIntervalSec: Number(settingsDraft.previewIntervalSec) || 1.0,
          updateManifestUrl: String(settingsDraft.updateManifestUrl || '').trim(),
          tunnelCustomUrl: String(settingsDraft.tunnelCustomUrl || '').trim(),
          incomingOnly: settingsDraft.incomingOnly !== false,
          brainSyncSourceUrl: String(settingsDraft.brainSyncSourceUrl || '').trim(),
          brainSyncIntervalMin: Number(settingsDraft.brainSyncIntervalMin) || 10
        };
        if (settingsDraft.nvrPass) payload.nvrPass = settingsDraft.nvrPass;
        if (settingsDraft.clearPin) payload.clearPin = true;
        else if (settingsDraft.pin) payload.pin = settingsDraft.pin;
        if (settingsDraft.clearTunnelToken) payload.clearTunnelToken = true;
        else if (settingsDraft.tunnelToken) payload.tunnelToken = settingsDraft.tunnelToken;
        var res = await fetchJson('/api/settings', { method: 'POST', body: JSON.stringify({ settings: payload }) });
        if (res && res.settings) {
          settingsDraft.nvrPass = '';
          settingsDraft.pin = '';
          settingsDraft.clearPin = false;
          settingsDraft.hasNvrPass = !!res.settings.hasNvrPass;
          settingsDraft.hasPin = !!res.settings.hasPin;
          settingsDraft.updateManifestUrl = res.settings.updateManifestUrl || '';
          settingsDraft.tunnelToken = '';
          settingsDraft.clearTunnelToken = false;
          settingsDraft.hasTunnelToken = !!res.settings.hasTunnelToken;
          settingsDraft.tunnelCustomUrl = res.settings.tunnelCustomUrl || '';
          settingsDraft.brainSyncSourceUrl = res.settings.brainSyncSourceUrl || '';
          settingsDraft.brainSyncIntervalMin = Number(res.settings.brainSyncIntervalMin) || 10;
          if (res.settings.nvrIp) NVR_IP = res.settings.nvrIp;
          onPinChanged(!!res.pinRequired);
        }
        onFlash('✓ บันทึกการตั้งค่า NVR6 & ระบบลง config.json แล้ว');
      } catch (err) {
        onFlash('บันทึกการตั้งค่าไม่สำเร็จ: ' + (err && err.message ? err.message : 'error'));
      } finally {
        settingsSaving = false;
        if (!destroyed) render();
      }
    }

    function scheduleTunnelPoll() {
      clearTimeout(tunnelPollTimer);
      var t = settingsMeta && settingsMeta.tunnel;
      if (destroyed || !showAgentDrawer || !t) return;
      if (t.state === 'installing' || t.state === 'starting') {
        tunnelPollTimer = setTimeout(function () {
          if (!destroyed && showAgentDrawer) loadSettingsFromServer(false);
        }, 2000);
      }
    }

    async function toggleOnlineTunnel(wantStart) {
      if (tunnelBusy) return;
      tunnelBusy = true;
      render();
      try {
        var res = await fetchJson('/api/settings', {
          method: 'POST',
          body: JSON.stringify({ action: wantStart ? 'start_tunnel' : 'stop_tunnel' })
        });
        if (settingsMeta && res && res.tunnel) settingsMeta.tunnel = res.tunnel;
        if (res && res.settings) {
          settingsDraft.hasPin = !!res.settings.hasPin;
          onPinChanged(!!res.pinRequired);
        }
        onFlash(wantStart ? '☁️ กำลังเปิดลิงก์ออนไลน์ Cloudflare Tunnel…' : '⏹ ปิดลิงก์ออนไลน์แล้ว');
        scheduleTunnelPoll();
      } catch (err) {
        onFlash('สั่งงานลิงก์ออนไลน์ไม่สำเร็จ: ' + (err && err.message ? err.message : 'error'));
      } finally {
        tunnelBusy = false;
        if (!destroyed) render();
      }
    }

    function waitAndReloadAfterRestart() {
      var tries = 0;
      var sawDown = false;
      function poll() {
        if (destroyed) return;
        tries++;
        if (tries > 25) {
          updateStatusMsg = 'รีสตาร์ทใช้เวลานานกว่าปกติ — กรุณากด F5 รีเฟรชหน้าเว็บด้วยตนเอง';
          render();
          return;
        }
        fetch('/health', { cache: 'no-store' }).then(function (r) {
          if (r && r.ok && (sawDown || tries >= 3)) {
            window.location.reload();
            return;
          }
          if (r && !r.ok) sawDown = true;
          setTimeout(poll, 1500);
        }).catch(function () {
          sawDown = true;
          setTimeout(poll, 1500);
        });
      }
      setTimeout(poll, 1600);
    }

    async function uploadUpdateZip(file) {
      if (updateBusy || !file) return;
      if (!window.confirm('ยืนยันอัปเดตโปรแกรมจากไฟล์ "' + file.name + '"?\n(ระบบจะไม่ลบ config.json และข้อมูลเดิม และจะรีสตาร์ทอัตโนมัติ)')) return;
      updateBusy = true;
      updateStatusMsg = 'กำลังอัปโหลดและตรวจความปลอดภัยไฟล์ ' + file.name + '…';
      render();
      try {
        var headers = { 'Content-Type': 'application/zip' };
        var tok = getToken();
        if (tok) headers['X-SOC-Token'] = tok;
        var res = await fetch('/api/update-zip', { method: 'POST', headers: headers, body: file });
        var data = await res.json().catch(function () { return null; });
        if (res.status === 401) {
          onUnauthorized();
          throw new Error((data && data.error) || 'ต้องใส่รหัส PIN ก่อนอัปเดต');
        }
        if (!res.ok || !data) throw new Error((data && data.error) || ('HTTP ' + res.status));
        updateStatusMsg = '✓ ' + (data.message || 'อัปเดตสำเร็จ') + ' (' + (data.updatedCount || 0) + ' ไฟล์)';
        onFlash(updateStatusMsg);
        if (data.restarting) {
          updateStatusMsg += ' — กำลังรอระบบกลับมาออนไลน์แล้วรีโหลดหน้าเว็บ…';
          waitAndReloadAfterRestart();
        }
      } catch (err) {
        updateStatusMsg = '✕ อัปเดตผ่าน ZIP ไม่สำเร็จ: ' + (err && err.message ? err.message : 'error');
        onFlash(updateStatusMsg);
      } finally {
        updateBusy = false;
        if (!destroyed) render();
      }
    }

    async function checkRemoteUpdate() {
      if (updateBusy) return;
      var url = String(settingsDraft.updateManifestUrl || '').trim();
      if (!url) {
        updateStatusMsg = 'กรุณาวางลิงก์ manifest.json ก่อนตรวจหาเวอร์ชันใหม่';
        render();
        return;
      }
      updateBusy = true;
      updateStatusMsg = 'กำลังตรวจสอบเวอร์ชันใหม่จากลิงก์ manifest.json…';
      render();
      try {
        var res = await fetchJson('/api/settings', {
          method: 'POST',
          body: JSON.stringify({ action: 'check_update', manifestUrl: url })
        });
        updateInfo = (res && res.update) || null;
        if (updateInfo && updateInfo.hasUpdate) {
          updateStatusMsg = '✨ พบเวอร์ชันใหม่ v' + updateInfo.latestVersion + ' (ปัจจุบัน v' + updateInfo.currentVersion + ')' + (updateInfo.notes ? ' — ' + updateInfo.notes : '');
        } else if (updateInfo) {
          updateStatusMsg = '✓ ใช้งานเวอร์ชันล่าสุดแล้ว (v' + updateInfo.currentVersion + ')';
        }
      } catch (err) {
        updateInfo = null;
        updateStatusMsg = '✕ ตรวจหาอัปเดตไม่สำเร็จ: ' + (err && err.message ? err.message : 'error');
        onFlash(updateStatusMsg);
      } finally {
        updateBusy = false;
        if (!destroyed) render();
      }
    }

    async function applyRemoteUpdate() {
      if (updateBusy) return;
      var url = String(settingsDraft.updateManifestUrl || '').trim();
      if (!url) return;
      var verTxt = (updateInfo && updateInfo.latestVersion) ? ('v' + updateInfo.latestVersion) : 'เวอร์ชันใหม่';
      if (!window.confirm('ยืนยันดาวน์โหลดและอัปเดตเป็น ' + verTxt + '?\n(ระบบจะตรวจ SHA-256 และไม่ลบ config.json หรือข้อมูลเดิม)')) return;
      updateBusy = true;
      updateStatusMsg = 'กำลังดาวน์โหลดและตรวจสอบ SHA-256 เพื่ออัปเดตเป็น ' + verTxt + '…';
      render();
      try {
        var res = await fetchJson('/api/settings', {
          method: 'POST',
          body: JSON.stringify({ action: 'apply_update', manifestUrl: url })
        });
        updateStatusMsg = '✓ ' + ((res && res.message) || 'อัปเดตสำเร็จ') + ' (' + ((res && res.updatedCount) || 0) + ' ไฟล์)';
        onFlash(updateStatusMsg);
        if (res && res.restarting) {
          updateStatusMsg += ' — กำลังรอระบบกลับมาออนไลน์แล้วรีโหลดหน้าเว็บ…';
          waitAndReloadAfterRestart();
        }
      } catch (err) {
        updateStatusMsg = '✕ อัปเดตจาก GitHub/URL ไม่สำเร็จ: ' + (err && err.message ? err.message : 'error');
        onFlash(updateStatusMsg);
      } finally {
        updateBusy = false;
        if (!destroyed) render();
      }
    }

    async function loadEvents(silent) {
      if (destroyed) return;
      if (!silent) { loading = true; render(); }
      apiError = '';
      try {
        var data = await callApi({ action: 'list', date: activeDate });
        events = Array.isArray(data.events) ? data.events : [];
        agentStatus = data.agentStatus || null;
        agentCommand = data.agentCommand || null;
        liveFrame = data.liveFrame || null;
        if (data.camFrames && typeof data.camFrames === 'object') camFrames = data.camFrames;
        if (Array.isArray(data.timeline)) timelineFrames = data.timeline;
        if (Array.isArray(data.aiDecisions)) aiDecisions = data.aiDecisions;
        if (data.control && typeof data.control === 'object') {
          runtimeControl = data.control;
          if (runtimeControl.speedMode) remoteSpeedMode = runtimeControl.speedMode;
        }
        if (data.cameraNode && typeof data.cameraNode === 'object') {
          cameraNode = data.cameraNode;
          if (Array.isArray(data.cameraNode.cameras) && data.cameraNode.cameras.length) {
            syncCamerasFromServer(data.cameraNode.cameras);
            if (!CAMERAS.some(function (c) { return c.id === remoteCam; })) remoteCam = CAMERAS[0].id;
          }
        }
        if (data.syncMeta && typeof data.syncMeta === 'object') lastSyncMeta = data.syncMeta;
        connFailCount = 0;
        connState = 'online';
        disconnectedAt = 0;
        if (agentStatus && typeof agentStatus.eventsFound === 'number') {
          lastKnownEventsFound = agentStatus.eventsFound;
        }
        var rmSig = (cameraNode && cameraNode.remoteMonitor) ? (cameraNode.remoteMonitor.connected + '|' + cameraNode.remoteMonitor.agoSec) : '';
        var nodeSig = cameraNode ? (cameraNode.tunnelState + '|' + cameraNode.tunnelUrl + '|' + (cameraNode.recentLogs ? cameraNode.recentLogs.length : 0) + '|' + cameraNode.uptimeSec + '|' + rmSig) : '';
        lastLiveSig = computeLiveSig(agentStatus, liveFrame, agentCommand) + '|' + timelineFrames.length + '|' + aiDecisions.length + '|' + Object.keys(camFrames).length + '|' + nodeSig;
        lastStructSig = computeStructSig(agentStatus, agentCommand, liveFrame);
      } catch (err) {
        apiError = err && err.message ? err.message : 'โหลดข้อมูลไม่สำเร็จ';
        connFailCount++;
        if (!disconnectedAt) disconnectedAt = Date.now();
        connState = connFailCount >= 4 ? 'offline' : 'reconnecting';
      } finally {
        loading = false;
        if (!destroyed) render();
      }
    }

    async function pollLiveStatus() {
      if (destroyed || demoMode) return;
      try {
        var data = await callApi({ action: 'live_status' });
        if (destroyed) return;
        var wasOffline = (connState !== 'online');
        connFailCount = 0;
        connState = 'online';
        disconnectedAt = 0;
        agentStatus = data.agentStatus || agentStatus;
        agentCommand = data.agentCommand || agentCommand;
        liveFrame = data.liveFrame || liveFrame;
        if (data.camFrames && typeof data.camFrames === 'object') camFrames = data.camFrames;
        if (Array.isArray(data.timeline)) timelineFrames = data.timeline;
        if (Array.isArray(data.aiDecisions)) aiDecisions = data.aiDecisions;
        if (data.control && typeof data.control === 'object') runtimeControl = data.control;
        if (data.cameraNode && typeof data.cameraNode === 'object') {
          cameraNode = data.cameraNode;
          if (Array.isArray(data.cameraNode.cameras) && data.cameraNode.cameras.length) {
            syncCamerasFromServer(data.cameraNode.cameras);
            if (!CAMERAS.some(function (c) { return c.id === remoteCam; })) remoteCam = CAMERAS[0].id;
          }
        }
        var incomingMeta = (data.syncMeta && typeof data.syncMeta === 'object') ? data.syncMeta : null;
        var eventsChanged = !!(incomingMeta && lastSyncMeta && (
          incomingMeta.totalEvents !== lastSyncMeta.totalEvents ||
          incomingMeta.latestEventAt !== lastSyncMeta.latestEventAt ||
          incomingMeta.activeJobId !== lastSyncMeta.activeJobId
        ));
        var staffChanged = !!(incomingMeta && lastSyncMeta && incomingMeta.latestStaffAt !== lastSyncMeta.latestStaffAt);
        if (wasOffline) {
          if (incomingMeta) lastSyncMeta = incomingMeta;
          resyncAllFromCamera('reconnect');
          return;
        }
        if (staffChanged) {
          loadStaffFromServer();
        }
        var foundNow = agentStatus && typeof agentStatus.eventsFound === 'number' ? agentStatus.eventsFound : lastKnownEventsFound;
        if (eventsChanged || (lastKnownEventsFound >= 0 && foundNow > lastKnownEventsFound)) {
          lastKnownEventsFound = foundNow;
          if (incomingMeta) lastSyncMeta = incomingMeta;
          loadEvents(true);
          return;
        }
        if (incomingMeta) lastSyncMeta = incomingMeta;
        lastKnownEventsFound = foundNow;
        updateConnBannerInPlace();
        var rmSig = (cameraNode && cameraNode.remoteMonitor) ? (cameraNode.remoteMonitor.connected + '|' + cameraNode.remoteMonitor.agoSec) : '';
        var nodeSig = cameraNode ? (cameraNode.tunnelState + '|' + cameraNode.tunnelUrl + '|' + (cameraNode.recentLogs ? cameraNode.recentLogs.length : 0) + '|' + cameraNode.uptimeSec + '|' + rmSig) : '';
        var nextSig = computeLiveSig(agentStatus, liveFrame, agentCommand) + '|' + timelineFrames.length + '|' + aiDecisions.length + '|' + Object.keys(camFrames).length + '|' + nodeSig;
        if (nextSig === lastLiveSig) return;
        var nextStructSig = computeStructSig(agentStatus, agentCommand, liveFrame);
        var onlyFrameChanged = (nextStructSig === lastStructSig);
        lastLiveSig = nextSig;
        lastStructSig = nextStructSig;
        var activeEl = typeof document !== 'undefined' ? document.activeElement : null;
        var isTyping = !!(editingId || lightboxEv || liveLightbox || showAgentDrawer || showStaffDrawer || (activeEl && container.contains(activeEl) && /^(INPUT|TEXTAREA|SELECT)$/i.test(activeEl.tagName)));
        if (onlyFrameChanged || isTyping || scrubSeq !== null) {
          patchLiveDomInPlace(agentStatus, liveFrame, camFrames, timelineFrames, aiDecisions, agentStatus && agentStatus.huntQueue, cameraNode);
          return;
        }
        render();
      } catch (_) {
        connFailCount++;
        if (!disconnectedAt) disconnectedAt = Date.now();
        if (connFailCount >= 4) connState = 'offline';
        else if (connFailCount >= 2) connState = 'reconnecting';
        updateConnBannerInPlace();
      }
    }

    async function sendLiveControl(patch, flashMsg) {
      if (demoMode) {
        if (patch.speedMode) { remoteSpeedMode = patch.speedMode; runtimeControl.speedMode = patch.speedMode; }
        if (typeof patch.paused === 'boolean') runtimeControl.paused = patch.paused;
        if (flashMsg) onFlash(flashMsg + ' (พรีวิว)');
        render();
        return;
      }
      try {
        var res = await callApi({ action: 'control', control: patch });
        if (res && res.control) {
          runtimeControl = res.control;
          if (runtimeControl.speedMode) remoteSpeedMode = runtimeControl.speedMode;
        }
        if (flashMsg) onFlash(flashMsg);
      } catch (err) {
        onFlash('ส่งคำสั่งควบคุมไม่สำเร็จ: ' + (err && err.message ? err.message : 'error'));
      }
      if (!destroyed) render();
    }

    async function sendRemoteCommand(op) {
      if (cmdSending) return;
      cmdSending = true;
      render();
      try {
        var mode = op === 'snapshot' ? 'test' : remoteMode;
        var cams = op === 'stop' ? [] : (mode === 'test' ? [remoteCam] : resolveRemoteCameras(remotePreset, remoteCam));
        var workers = cams.length === 1 ? 1 : (cams.length === 0 ? 4 : Math.min(4, cams.length));
        var res = await callApi({
          action: 'command',
          command: {
            op: op,
            mode: mode,
            mission: remoteMission,
            speedMode: remoteSpeedMode,
            date: remoteDate,
            startTime: remoteStart,
            endTime: remoteEnd,
            cameras: cams,
            workers: workers,
            durationMin: mode === 'playback' ? calcRangeMinutes(remoteStart, remoteEnd) : 0,
            targetPlate: remoteTargetPlate.trim(),
            targetColor: remoteMission === 'person_only' ? remoteTargetColor : ''
          }
        });
        if (res && res.command) {
          agentCommand = res.command;
          lastCmdSentAt = Date.now();
          if (op === 'start') scrubSeq = null;
          onFlash(
            op === 'stop' ? '⏹ หยุดการทำงานของระบบ AI แล้ว'
              : '✓ เริ่มสั่งงานกล้อง NVR6 แล้ว ภาพสดจะอัปเดตทุก ~1 วินาที'
          );
        }
      } catch (err) {
        onFlash('ส่งคำสั่งไม่สำเร็จ: ' + (err && err.message ? err.message : 'error'));
      } finally {
        cmdSending = false;
        if (!destroyed) render();
      }
    }

    function readFileAsDataUrl(file) {
      return new Promise(function (resolve) {
        var r = new FileReader();
        r.onload = function () { resolve(String(r.result || '')); };
        r.onerror = function () { resolve(''); };
        r.readAsDataURL(file);
      });
    }

    function compressImageDataUrl(dataUrl) {
      return new Promise(function (resolve) {
        var img = new Image();
        img.onload = function () {
          var maxW = 720;
          var scale = img.width > maxW ? (maxW / img.width) : 1;
          var w = Math.max(1, Math.round(img.width * scale));
          var h = Math.max(1, Math.round(img.height * scale));
          var c = document.createElement('canvas');
          c.width = w; c.height = h;
          c.getContext('2d').drawImage(img, 0, 0, w, h);
          resolve(c.toDataURL('image/jpeg', 0.72));
        };
        img.onerror = function () { resolve(dataUrl); };
        img.src = dataUrl;
      });
    }

    hiddenImport.addEventListener('change', async function () {
      var picked = Array.prototype.slice.call(hiddenImport.files || []);
      hiddenImport.value = '';
      if (!picked.length) return;
      var byPair = {};
      for (var i = 0; i < picked.length; i++) {
        var f = picked[i];
        if (!/^image\//i.test(f.type)) continue;
        var rawUrl = await readFileAsDataUrl(f);
        var url = await compressImageDataUrl(rawUrl);
        var base = f.name.replace(/_(car|person)\.[a-z0-9]+$/i, '').replace(/\.[a-z0-9]+$/i, '');
        var isPerson = /_person\./i.test(f.name);
        if (!byPair[base]) {
          byPair[base] = {
            id: 'imp_' + Date.now().toString(36) + '_' + i,
            date: new Date(Date.now() + 7 * 3600 * 1000).toISOString().slice(0, 10),
            capturedAt: f.lastModified || Date.now(),
            plate: base.slice(0, 20),
            province: '',
            plateConf: 0,
            entryCam: 'FD-OD-2-7',
            parkCam: 'FD-OD-2-4',
            zone: 'นำเข้าจากเครื่อง',
            vehicleType: 'รถยนต์',
            vehicleColor: '',
            staffName: '',
            staffDept: '',
            isStaff: false,
            status: 'pending',
            note: 'นำเข้าไฟล์: ' + f.name,
            carImg: '',
            personImg: '',
            source: 'local-import'
          };
        }
        if (isPerson) byPair[base].personImg = url; else byPair[base].carImg = url;
      }
      var created = Object.keys(byPair).map(function (k) { return byPair[k]; });
      if (!created.length) { onFlash('กรุณาเลือกไฟล์ภาพ (.jpg / .png) จากโฟลเดอร์ captures'); return; }
      demoMode = false;
      events = created.concat(events);
      render();
      onFlash('✓ นำเข้าภาพตรวจจับเข้าหน้าจอแล้ว ' + created.length + ' รายการ (แสดงเฉพาะในหน้านี้จนกว่าจะบันทึก)');
    });

    function triggerDownloadBlob(blob, filename) {
      var url = URL.createObjectURL(blob);
      var a = document.createElement('a');
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
    }

    function downloadCsvFallback(list) {
      var headers = ['วันที่', 'เวลา', 'ทะเบียนรถ', 'จังหวัด', 'ความแม่นยำ (%)', 'กล้องเก็บป้าย', 'กล้องจุดจอด', 'โซน', 'เจ้าหน้าที่', 'แผนก', 'สถานะ', 'หมายเหตุ'];
      var lines = [headers.join(',')];
      (list || []).forEach(function (ev) {
        var row = [
          formatThaiDate(ev.date),
          formatTime(ev.capturedAt),
          ev.plate || '—',
          ev.province || '',
          ev.plateConf || 0,
          ev.entryCam || '',
          ev.parkCam || '',
          ev.zone || '',
          ev.staffName || (ev.isStaff ? 'เจ้าหน้าที่' : 'รถภายนอก/รอตรวจ'),
          ev.staffDept || '',
          ev.status === 'verified' ? 'ยืนยันแล้ว' : ev.status === 'alert' ? 'แจ้งตรวจสอบ' : 'รอตรวจ',
          ev.note || ''
        ].map(function (v) { return '"' + String(v).replace(/"/g, '""') + '"'; });
        lines.push(row.join(','));
      });
      var blob = new Blob(['\uFEFF' + lines.join('\r\n')], { type: 'text/csv;charset=utf-8' });
      triggerDownloadBlob(blob, 'SOC_CCTV_AI_' + new Date().toISOString().slice(0, 10) + '.csv');
      onFlash('✓ ส่งออกรายงาน CSV แล้ว (' + list.length + ' รายการ)');
    }

    async function exportExcel(list, fmt) {
      var format = fmt === 'csv' ? 'csv' : 'xlsx';
      var dayTag = new Date().toISOString().slice(0, 10);
      try {
        var res = await fetch('/api/export', {
          method: 'POST',
          headers: getAuthHeaders(),
          body: JSON.stringify({ format: format, events: list })
        });
        if (!res.ok) throw new Error('HTTP ' + res.status);
        var blob = await res.blob();
        triggerDownloadBlob(blob, 'SOC_CCTV_AI_' + dayTag + '.' + format);
        onFlash('✓ ส่งออกรายงาน ' + format.toUpperCase() + ' แล้ว (' + list.length + ' รายการ)');
      } catch (_) {
        downloadCsvFallback(list);
      }
    }

    function render() {
      if (destroyed) return;
      var activeEl = typeof document !== 'undefined' ? document.activeElement : null;
      var isEditableFocus = !!(activeEl && container.contains(activeEl) && /^(INPUT|TEXTAREA|SELECT)$/i.test(activeEl.tagName));
      var activeKey = isEditableFocus ? activeEl.getAttribute('data-scai') : null;
      var activeSel = activeKey && typeof activeEl.selectionStart === 'number'
        ? { start: activeEl.selectionStart, end: activeEl.selectionEnd } : null;
      var prevScrollX = typeof window !== 'undefined' ? (window.scrollX || window.pageXOffset || 0) : 0;
      var prevScrollY = typeof window !== 'undefined' ? (window.scrollY || window.pageYOffset || 0) : 0;
      var prevHeight = container.offsetHeight || 0;

      var staffList = parseStaffLines(staffText);
      var rawList = demoMode ? buildSampleEvents() : events;
      var enriched = enrichEvents(rawList, staffList);
      var stats = computeStats(enriched);
      var visible = filterEvents(enriched, { query: query, camera: activeCam, tab: activeTab, date: activeDate });

      var camByRole = {
        plate: CAMERAS.filter(function (c) { return c.role === 'plate'; }),
        hybrid: CAMERAS.filter(function (c) { return c.role === 'hybrid'; }),
        park: CAMERAS.filter(function (c) { return c.role === 'park'; }),
        person: CAMERAS.filter(function (c) { return c.role === 'person'; })
      };

      var html = '<div class="scai-wrap">';

      var selectedEv = visible.filter(function (x) { return x.id === selectedId; })[0] || visible[0] || null;
      var ag = agentStatus;
      var agAgeSec = ag && ag.updatedAt ? Math.max(0, Math.round((Date.now() - Number(ag.updatedAt)) / 1000)) : 999999;
      var agOnline = !!(ag && agAgeSec < 240);
      var agState = ag ? String(ag.state || '') : '';
      var agRunning = !!(agOnline && (agState === 'running' || agState === 'installing'));
      var agBadgeCls = demoMode ? 'is-demo'
        : agState === 'error' ? 'is-err'
        : agState === 'done' ? 'is-ok'
        : agState === 'installing' ? 'is-warn'
        : agOnline ? '' : 'is-warn';
      var agBadgeText = demoMode
        ? 'โหมดพรีวิวตัวอย่าง · ไม่บันทึกข้อมูลจริง'
        : (agOnline
          ? (agState === 'done' ? 'สแกนเสร็จสมบูรณ์' : agState === 'standby' ? 'เครื่องกล้องออนไลน์ · พร้อมรับคำสั่ง' : agState === 'error' ? 'เครื่องกล้องแจ้งข้อผิดพลาด' : agState === 'installing' ? 'กำลังติดตั้งระบบบนเครื่องกล้อง…' : 'เครื่องกล้องออนไลน์ · ' + (ag.mode === 'live' ? 'ดูสด AI' : ag.mode === 'test' ? 'ดึงภาพสด' : 'สแกนย้อนหลัง'))
          : (stats.total > 0 ? 'พร้อมใช้งาน · มีข้อมูลตรวจจับ' : 'รอเครื่องกล้องเชื่อมต่อ'));

      /* 1. White Main-Site Command Header + Full Live Agent Status + 4 Clickable KPIs */
      html += '<section class="scai-hero">'
        + '<div class="scai-hero-bar">'
        + '<div style="min-width:0;display:flex;flex-direction:column;gap:4px;">'
        + '<div class="scai-title-row">'
        + '<span style="font-size:18px;">' + (isRemoteConsole ? '🖥️' : '📹') + '</span>'
        + '<b style="font-size:16px;letter-spacing:-0.2px;color:var(--text);">' + (isRemoteConsole ? 'ศูนย์ควบคุมหลัก · SOC Vision AI' : 'เครื่องกล้องหน้างาน · SOC Vision AI') + '</b>'
        + '<span class="scai-badge-live ' + agBadgeCls + '"><span class="scai-dot"></span><span>' + escapeHtml(agBadgeText) + '</span></span>'
        + (function () {
          var sp = computeSyncPill();
          return '<span data-scai-live="sync-pill" style="display:inline-flex;align-items:center;gap:5px;padding:3px 9px;border-radius:99px;font-size:11px;font-weight:700;border:1px solid ' + sp.bd + ';background:' + sp.bg + ';color:' + sp.color + ';">' + escapeHtml(sp.text) + '</span>';
        })()
        + '</div>'
        + '<div class="scai-tele">'
        + '<span><b>NVR6 (' + NVR_IP + ')</b></span>'
        + '<span><b>' + CAMERAS.length + ' กล้องเชื่อมต่อเนื่อง</b> (ป้าย ' + camByRole.plate.length + ' · ผสม ' + camByRole.hybrid.length + ' · ลานจอด ' + camByRole.park.length + (camByRole.person.length ? (' · บุคคล ' + camByRole.person.length) : '') + ')</span>'
        + '<span>รายชื่อเจ้าหน้าที่: <b>' + staffList.length + ' คัน</b></span>'
        + '</div></div>'
        + '<div class="scai-actions">'
        + '<button type="button" class="scai-btn" data-scai="toggle-staff">🪪 ทะเบียนเจ้าหน้าที่ (' + staffList.length + ')</button>'
        + '<button type="button" class="scai-btn" data-scai="export-excel" ' + (!visible.length ? 'disabled' : '') + '>📊 Excel</button>'
        + '<button type="button" class="scai-btn" data-scai="export-csv" ' + (!visible.length ? 'disabled' : '') + '>📄 CSV</button>'
        + '<button type="button" class="scai-btn danger" data-scai="clear-job-date" ' + (demoMode || !activeDate ? 'disabled' : '') + ' title="ลบภาพและเคสทั้งหมดของวันที่ ' + escapeHtml(activeDate || '') + ' (หลังเซฟ/ส่งออกรายงานเสร็จแล้ว)">🗑️ ลบงานวันนี้</button>'
        + '<button type="button" class="scai-btn soft" data-scai="refresh" ' + (loading ? 'disabled' : '') + '>↻ รีเฟรช</button>'
        + '<button type="button" class="scai-btn ' + (demoMode ? 'warn' : '') + '" data-scai="toggle-demo">' + (demoMode ? '✕ ปิดพรีวิว' : '🧪 พรีวิว') + '</button>'
        + '<button type="button" class="scai-btn" data-scai="import-local">📥 นำเข้า</button>'
        + (function () {
          var availUpd = (updateInfo && updateInfo.hasUpdate) ? updateInfo
            : (cameraNode && cameraNode.latestUpdate && cameraNode.latestUpdate.hasUpdate ? cameraNode.latestUpdate : null);
          if (availUpd) {
            return '<button type="button" class="scai-btn primary" data-scai="quick-update" ' + (updateBusy ? 'disabled' : '') + ' title="เปลี่ยนเป็นเวอร์ชันใหม่ทันทีโดยคงการตั้งค่าทุกอย่างเหมือนเดิม">⬆️ อัปเดต v' + escapeHtml(availUpd.latestVersion) + ' ทันที</button>';
          }
          return '<button type="button" class="scai-btn" data-scai="quick-update" ' + (updateBusy ? 'disabled' : '') + ' title="อัปเดตเวอร์ชันทันที (กดแล้วเปลี่ยนเลย ตั้งค่าทุกอย่างเหมือนเดิม)">⬆️ อัปเดต</button>';
        })()
        + '<button type="button" class="scai-btn ' + (roiModalOpen ? 'soft' : '') + '" data-scai="open-roi">📐 โซน ROI</button>'
        + '<button type="button" class="scai-btn ' + (showAgentDrawer ? 'soft' : '') + '" data-scai="toggle-agent">⚙️ ตั้งค่า NVR6</button>'
        + '</div></div>';

      /* Full Live Agent Status Bar + Job Range & ETA (clean light surface) */
      var demoLf = demoMode ? buildDemoLiveFrame(demoTick) : null;
      var effAg = demoMode ? {
        state: 'running',
        mode: 'playback',
        date: new Date(Date.now() + 7 * 3600 * 1000).toISOString().slice(0, 10),
        startTime: '06:00',
        endTime: '08:00',
        currentCam: 'FD-OD-2-7 (D16)',
        doneCams: 0,
        totalCams: 1,
        eventsFound: 3,
        device: 'CPU (ตัวอย่าง)',
        host: 'DESKTOP-OHM5NDT',
        startedAt: Date.now() - 135000,
        durationMin: 120,
        clipTime: demoLf.clipTime,
        masterClock: demoLf.clipTime,
        activeEyes: ['FD-OD-2-1', 'FD-OD-2-2', 'FD-OD-2-7'],
        cpuPct: 42,
        speedCap: 16,
        dedupSkipped: 3,
        verifyAudit: {
          state: 'verified',
          failedSlices: 0,
          missedHunts: 1,
          unreadablePlates: 1,
          totalChecks: 2,
          doneChecks: 2,
          recovered: 1,
          summary: '✓ ตรวจทวนซ้ำครบ 2 จุด · เก็บตกเพิ่ม 1 เคส'
        },
        progressPct: demoLf.progressPct,
        etaSec: demoLf.etaSec,
        frameSeq: demoLf.frameSeq,
        message: demoLf.message,
        updatedAt: Date.now()
      } : ag;
      var effOnline = demoMode ? true : agOnline;
      var effState = effAg ? String(effAg.state || '') : '';
      var agDotColor = !effAg ? '#94a3b8' : effState === 'error' ? 'var(--danger)' : effState === 'done' ? 'var(--ok)' : effOnline ? 'var(--accent)' : 'var(--warn)';
      var agTotal = effAg && effAg.totalCams ? effAg.totalCams : ((CAMERAS && CAMERAS.length) || 36);
      var agDone = effAg ? Math.min(agTotal, Number(effAg.doneCams) || 0) : 0;
      var agPct = effAg && Number(effAg.progressPct) > 0
        ? Math.min(100, Number(effAg.progressPct))
        : (effState === 'done' ? 100 : (agTotal > 0 ? Math.round((agDone / agTotal) * 100) : 0));
      var agDurMin = effAg ? (Number(effAg.durationMin) || (effAg.mode === 'playback' ? calcRangeMinutes(effAg.startTime, effAg.endTime) : 0)) : 0;
      var agRangeTxt = '';
      if (effAg) {
        if (effAg.mode === 'playback') {
          agRangeTxt = 'ดูย้อนหลัง ' + (effAg.date ? formatThaiDate(effAg.date) + ' · ' : '') + (effAg.startTime || '06:00') + '–' + (effAg.endTime || '08:00') + ' น.' + (agDurMin ? (' (รวม ' + agDurMin + ' นาที)') : '');
        } else if (effAg.mode === 'live') {
          var stClock = effAg.startedAt ? formatTime(effAg.startedAt).slice(0, 5) : '';
          var endClock = (effAg.startedAt && agDurMin > 0) ? formatTime(effAg.startedAt + agDurMin * 60000).slice(0, 5) : '';
          agRangeTxt = agDurMin > 0
            ? ('ดูสด ' + (stClock && endClock ? (stClock + '–' + endClock + ' น. · ') : '') + 'รวม ' + agDurMin + ' นาที')
            : ('ดูสดต่อเนื่อง' + (stClock ? (' ตั้งแต่ ' + stClock + ' น.') : ''));
        } else if (effAg.mode === 'test') {
          agRangeTxt = 'โหมดดึงภาพสด 1 เฟรม';
        } else if (effState === 'standby') {
          agRangeTxt = 'สแตนด์บายพร้อมรับคำสั่งจากหน้าเว็บ (เลือกกล้องและกดสั่งงานด้านล่างได้เลย)';
        }
      }
      if (effAg && effAg.mission && MISSION_LABELS[effAg.mission]) {
        agRangeTxt += (agRangeTxt ? ' · ' : '') + 'ภารกิจ: ' + MISSION_LABELS[effAg.mission];
      }
      var agElapsedSec = (effAg && effAg.startedAt && effState === 'running') ? Math.max(0, Math.round((Date.now() - Number(effAg.startedAt)) / 1000)) : 0;
      var agEtaSec = (effAg && typeof effAg.etaSec === 'number') ? effAg.etaSec : -1;
      var agEtaTxt = effState === 'done'
        ? '✓ งานจบสมบูรณ์แล้ว'
        : (effState === 'running'
          ? (agEtaSec > 0
            ? ('เหลืออีก ~' + formatDurationThai(agEtaSec) + ' (คาดว่าจบ ~' + formatTime(Date.now() + agEtaSec * 1000).slice(0, 5) + ' น.)')
            : (effAg && effAg.mode === 'live' && agDurMin === 0 ? 'ทำงานต่อเนื่องจนกว่าจะกดหยุด' : 'กำลังคำนวณเวลาคงเหลือ…'))
          : '');
      var agTimeAgo = !effAg ? '—' : (demoMode ? 'จำลองสดทุก 2 วิ' : (agAgeSec < 60 ? ('อัปเดต ' + agAgeSec + ' วิที่แล้ว') : agAgeSec < 3600 ? ('อัปเดต ' + Math.round(agAgeSec / 60) + ' นาทีที่แล้ว') : ('อัปเดตเวลา ' + formatTime(effAg.updatedAt) + ' น.')));
      html += '<div class="scai-status-bar" style="border-left-color:' + agDotColor + ';">'
        + '<div class="scai-status-row">'
        + '<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">'
        + '<span style="display:inline-flex;align-items:center;gap:6px;font-weight:700;color:' + agDotColor + ';"><span style="width:9px;height:9px;border-radius:99px;background:' + agDotColor + ';"></span>'
        + escapeHtml(demoMode ? 'จำลองการทำงานสด AI (พรีวิว)' : (!effAg ? 'สถานะเครื่องกล้อง: รอเชื่อมต่อ' : effState === 'error' ? 'สถานะเครื่องกล้อง: แจ้งข้อผิดพลาด' : effState === 'done' ? 'สถานะเครื่องกล้อง: สแกนเสร็จสิ้น' : effState === 'standby' ? 'สถานะเครื่องกล้อง: ออนไลน์พร้อมรับคำสั่ง' : effState === 'installing' ? 'สถานะเครื่องกล้อง: กำลังติดตั้งไลบรารี' : effOnline ? 'สถานะเครื่องกล้อง: กำลังทำงาน' : 'สถานะเครื่องกล้อง: หยุดส่งสัญญาณ')) + '</span>'
        + '<span style="color:var(--muted);">· ' + escapeHtml(agRangeTxt || 'ยังไม่ได้รับสัญญาณจากเครื่องกล้อง (เปิด START_SOC_AI ที่เครื่องกล้องเพื่อเริ่ม)') + '</span>'
        + '<span data-scai-live="status-cam" style="font-family:\'IBM Plex Mono\',monospace;font-weight:700;color:var(--accent);background:var(--panel);border:1px solid var(--line-2);padding:1px 7px;border-radius:6px;font-size:11.5px;display:' + (effAg && effAg.currentCam ? 'inline-block' : 'none') + ';">' + (effAg && effAg.currentCam ? ('กล้อง: ' + escapeHtml(effAg.currentCam)) : '') + '</span>'
        + '</div>'
        + '<div style="display:flex;align-items:center;gap:10px;font-size:11.5px;color:var(--muted);font-family:\'IBM Plex Mono\',monospace;">'
        + (effAg && effAg.device ? '<span>' + escapeHtml(effAg.device) + '</span>' : '')
        + (effAg && effAg.host ? '<span>PC: ' + escapeHtml(effAg.host) + (effAg.agentVersion ? (' · v' + escapeHtml(effAg.agentVersion)) : '') + '</span>' : '')
        + (effAg ? '<span data-scai-live="status-cam-pct"><b style="color:var(--text);">' + agDone + '/' + agTotal + '</b> กล้อง · <b style="color:var(--accent);">' + agPct + '%</b></span>' : '')
        + '<span data-scai-live="status-time-ago">' + escapeHtml(agTimeAgo) + '</span>'
        + '</div></div>'
        + (effAg ? '<div class="scai-prog-track"><div class="scai-prog-fill" data-scai-live="status-prog-fill" style="width:' + agPct + '%;"></div></div>' : '')
        + (effAg
          ? ('<div class="scai-status-telemetry">'
            + '<div style="display:flex;flex-wrap:wrap;gap:4px 12px;min-width:0;">'
            + '<span data-scai-live="status-clip-time" style="font-family:\'IBM Plex Mono\',monospace;color:var(--accent);font-weight:700;">' + (effAg.masterClock ? ('🕐 นาฬิกากลางพร้อมกัน: ' + escapeHtml(effAg.masterClock) + ' น.' + (Array.isArray(effAg.activeEyes) && effAg.activeEyes.length ? (' (มองพร้อมกัน ' + effAg.activeEyes.length + ' ตา)') : '')) : (effAg.clipTime ? ('🕒 คลิป ' + escapeHtml(effAg.clipTime) + ' น.') : '')) + '</span>'
            + '<span data-scai-live="status-elapsed">'
              + (agElapsedSec > 0 ? ('⏱️ ทำไปแล้ว: ' + escapeHtml(formatDurationThai(agElapsedSec))) : '')
              + ((effAg.cpuPct > 0 || effAg.speedCap < 16) ? (' · 🌡️ CPU ' + Math.round(effAg.cpuPct || 0) + '% (≤x' + (effAg.speedCap || 16) + ')') : '')
              + (effAg.dedupSkipped > 0 ? (' · 🛡️ กันซ้ำ ' + effAg.dedupSkipped) : '')
            + '</span>'
            + '</div>'
            + '<span data-scai-live="status-eta" style="font-weight:700;color:' + (effState === 'done' ? 'var(--ok)' : 'var(--accent)') + ';">' + (agEtaTxt ? ('⏳ ' + escapeHtml(agEtaTxt)) : '') + '</span>'
            + '</div>')
          : '')
        + (effAg ? '<div class="scai-status-msg" data-scai-live="verify-audit" style="font-weight:700;color:' + (effAg.verifyAudit && effAg.verifyAudit.state === 'running' ? 'var(--warn)' : 'var(--ok)') + ';display:' + (effAg.verifyAudit && effAg.verifyAudit.summary ? 'block' : 'none') + ';">' + escapeHtml((effAg.verifyAudit && effAg.verifyAudit.summary) || '') + '</div>' : '')
        + (effAg ? '<div class="scai-status-msg" data-scai-live="status-msg" style="color:' + (effState === 'error' ? 'var(--danger)' : 'var(--muted)') + ';">' + (effAg.message ? ('▸ ' + escapeHtml(effAg.message)) : '') + '</div>' : '')
        + '</div>';

      html += '<div class="scai-kpis">'
        + '<button type="button" class="scai-kpi ' + (activeTab === 'all' && !activeCam ? 'is-active' : '') + '" data-scai="kpi-tab" data-tab="all" style="border-top-color:var(--accent);"><span class="scai-kpi-lbl">ตรวจจับทั้งหมด</span><span class="scai-kpi-val" style="color:var(--accent);">' + stats.total + '</span><span class="scai-kpi-sub">ยืนยันแล้ว ' + stats.verified + ' · แจ้งตรวจ ' + stats.alert + '</span></button>'
        + '<button type="button" class="scai-kpi ' + (activeTab === 'staff' ? 'is-active' : '') + '" data-scai="kpi-tab" data-tab="staff" style="border-top-color:var(--ok);"><span class="scai-kpi-lbl">ตรงทะเบียนเจ้าหน้าที่</span><span class="scai-kpi-val" style="color:var(--ok);">' + stats.staff + '</span><span class="scai-kpi-sub">จับคู่อัตโนมัติจากรายชื่อ</span></button>'
        + '<button type="button" class="scai-kpi ' + (activeTab === 'unknown' ? 'is-active' : '') + '" data-scai="kpi-tab" data-tab="unknown" style="border-top-color:var(--warn);"><span class="scai-kpi-lbl">รถภายนอก / รอตรวจ</span><span class="scai-kpi-val" style="color:var(--warn);">' + stats.unknown + '</span><span class="scai-kpi-sub">คลิกเพื่อกรองเฉพาะเคสนี้</span></button>'
        + '<button type="button" class="scai-kpi ' + (activeTab === 'dual' ? 'is-active' : '') + '" data-scai="kpi-tab" data-tab="dual" style="border-top-color:#0284c7;"><span class="scai-kpi-lbl">หลักฐานครบ 2 ช็อต</span><span class="scai-kpi-val" style="color:#0284c7;">' + stats.dual + '</span><span class="scai-kpi-sub">มีทั้งภาพรถ/ป้าย + คนลงจากรถ</span></button>'
        + '</div></section>';

      /* Dedicated Camera PC Live Status & Telemetry Console (shown automatically on Camera PC, hidden on Remote Control Desk) */
      if (!isRemoteConsole) {
        var cn = cameraNode || {
          host: (effAg && effAg.host) || 'Camera PC', version: '1.3.4-local', port: 8088,
          lanUrl: window.location.origin, tunnelState: 'stopped', tunnelUrl: '', tunnelError: '',
          nvrIp: NVR_IP, rtspPort: 554, hasNvrPass: false, pinEnabled: false, uptimeSec: 0, recentLogs: []
        };
        var cnStMap = { running: '● กำลังทำงาน', standby: '● สแตนด์บายพร้อมรับคำสั่ง', done: '✓ สแกนเสร็จสิ้น', error: '✕ แจ้งข้อผิดพลาด', installing: '⏳ กำลังติดตั้งไลบรารี' };
        var cnJobState = (cnStMap[effState] || '● พร้อมทำงาน') + (effAg && effAg.mode ? (' (' + effAg.mode + ')') : '');
        var cnJobSub = ((effAg && effAg.currentCam) || 'รอกล้อง') + ' · ' + ((effAg && effAg.speedMode === 'auto') ? 'AI ' : '') + 'x' + Number((effAg && effAg.currentSpeed) || 1) + (effAg && effAg.clipTime ? (' · ' + effAg.clipTime) : '');
        var cnTunState = cn.tunnelState === 'online' ? '● ออนไลน์พร้อมรับเครื่องหลัก'
          : (cn.tunnelState === 'starting' || cn.tunnelState === 'installing' ? '⏳ กำลังเปิดอุโมงค์…'
            : (cn.tunnelState === 'error' ? ('✕ ' + (cn.tunnelError || 'เชื่อมต่อไม่สำเร็จ')) : 'ปิดอยู่ (LAN เท่านั้น)'));
        var cnHq = (effAg && effAg.huntQueue && effAg.huntQueue.total > 0) ? (' · คิว ' + effAg.huntQueue.captured + '/' + effAg.huntQueue.total + ' คัน') : '';
        var cnLogText = (Array.isArray(cn.recentLogs) && cn.recentLogs.length) ? cn.recentLogs.join('\n') : 'สแตนด์บายพร้อมรับคำสั่งจากเครื่องหลักหรือหน้าเว็บนี้…';
        html += '<section class="scai-node-panel">'
          + '<div class="scai-panel-head">'
          + '<div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">'
          + '<b style="font-size:13.5px;color:var(--text);">📹 แผงสถานะการทำงานเครื่องกล้อง (Camera Server Console)</b>'
          + '<span class="scai-proof-pill info" data-scai-live="node-uptime">⏱️ เปิดทำงานแล้ว ' + escapeHtml(formatDurationThai(cn.uptimeSec || 0)) + '</span>'
          + '</div>'
          + '<div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;">'
          + (cn.tunnelUrl ? '<button type="button" class="scai-btn soft" data-scai="node-copy-url" style="min-height:28px;padding:0 10px;">📋 คัดลอกลิงก์ให้เครื่องหลัก</button>' : '')
          + '<button type="button" class="scai-btn" data-scai="toggle-agent" style="min-height:28px;padding:0 10px;">⚙️ ตั้งค่า / Tunnel</button>'
          + '</div></div>'
          + '<div class="scai-node-grid">'
          + '<div class="scai-node-card"><span class="scai-node-lbl">🤖 สถานะงาน AI &amp; กล้องปัจจุบัน</span><span class="scai-node-val" data-scai-live="node-job-state">' + escapeHtml(cnJobState) + '</span><span class="scai-node-sub" data-scai-live="node-job-sub">' + escapeHtml(cnJobSub) + '</span></div>'
          + '<div class="scai-node-card"><span class="scai-node-lbl">☁️ ลิงก์ออนไลน์ &amp; คอนโทรลหลัก</span><span class="scai-node-val" data-scai-live="node-tun-state" style="color:' + (cn.tunnelState === 'online' ? 'var(--ok)' : 'var(--text)') + ';">' + escapeHtml(cnTunState) + '</span><span class="scai-node-sub" data-scai-live="node-tun-url">' + escapeHtml(cn.tunnelUrl || ('LAN: ' + (cn.lanUrl || ''))) + '</span><span class="scai-node-sub" data-scai-live="node-remote-state" style="font-weight:700;color:' + ((cn.remoteMonitor && cn.remoteMonitor.connected) ? 'var(--ok)' : (cn.remoteMonitor && cn.remoteMonitor.seenEver) ? 'var(--warn)' : 'var(--muted)') + ';">' + ((cn.remoteMonitor && cn.remoteMonitor.connected) ? '🖥️ เครื่องคอนโทรลหลัก: เชื่อมต่ออยู่ (ซิงก์สด)' : (cn.remoteMonitor && cn.remoteMonitor.seenEver) ? ('🟡 คอนโทรลหลักขาดการเชื่อมต่อ (' + (cn.remoteMonitor.agoSec || 0) + ' วิ) — รอซิงก์') : '⚪ คอนโทรลหลักยังไม่เชื่อมต่อ (เก็บข้อมูลรอซิงก์)') + '</span></div>'
          + '<div class="scai-node-card"><span class="scai-node-lbl">📡 กล้อง NVR6 &amp; ความปลอดภัย</span><span class="scai-node-val" data-scai-live="node-nvr-state">NVR6 ' + escapeHtml(cn.nvrIp || NVR_IP) + ':' + escapeHtml(cn.rtspPort || 554) + '</span><span class="scai-node-sub" data-scai-live="node-nvr-sub">' + (cn.hasNvrPass ? '✓ ตั้งรหัส NVR แล้ว' : '⚠️ ยังไม่ตั้งรหัส NVR') + ' · ' + (cn.pinEnabled ? '🔒 เปิด PIN' : '🔓 ไม่ล็อก PIN') + '</span></div>'
          + '<div class="scai-node-card"><span class="scai-node-lbl">📊 ความคืบหน้า &amp; ประสิทธิภาพเครื่อง</span><span class="scai-node-val" data-scai-live="node-perf-state">' + agDone + '/' + agTotal + ' กล้อง (' + agPct + '%) · พบ ' + ((effAg && effAg.eventsFound) || 0) + ' เคส</span><span class="scai-node-sub" data-scai-live="node-perf-sub">' + escapeHtml(((effAg && effAg.device) || 'Local') + cnHq + ((effAg && effAg.frameSeq) ? (' · เฟรม #' + effAg.frameSeq) : '')) + '</span></div>'
          + '</div>'
          + '<pre class="scai-node-logs" data-scai-live="node-logs">' + escapeHtml(cnLogText) + '</pre>'
          + '</section>';
      }

      html += '<div data-scai-live="conn-banner" style="display:none;padding:9px 14px;border-radius:11px;border:1px solid rgba(168,128,42,0.45);background:rgba(168,128,42,0.10);color:var(--warn);font-size:12.5px;font-weight:600;"></div>';
      if (apiError && !demoMode) {
        html += '<div style="padding:10px 14px;border-radius:11px;border:1px solid rgba(168,128,42,0.4);background:rgba(168,128,42,0.1);color:var(--warn);font-size:12.5px;">⚠️ ' + escapeHtml(apiError) + '</div>';
      }

      /* Optional Staff Whitelist Drawer */
      if (showStaffDrawer) {
        html += '<section class="scai-drawer">'
          + '<div class="scai-panel-head">'
          + '<b>🪪 รายชื่อทะเบียนรถเจ้าหน้าที่ (จับคู่อัตโนมัติเมื่อ AI ส่งภาพเข้า)</b>'
          + '<button type="button" class="scai-btn" data-scai="toggle-staff" style="min-height:28px;padding:0 10px;">ปิด</button>'
          + '</div>'
          + '<div style="font-size:12px;color:var(--muted);">พิมพ์บรรทัดละ 1 คัน รูปแบบ: <code>ทะเบียน, ชื่อเจ้าหน้าที่, แผนก</code> (บันทึกในเครื่องนี้ทันที)</div>'
          + '<textarea data-scai="staff-textarea" rows="5" class="scai-input" style="padding:9px 11px;height:auto;font-family:\'IBM Plex Mono\',monospace;resize:vertical;" placeholder="ฉจ 8794, คุณสมชาย ใจดี, วิศวกรรม&#10;กข 1234, พญ.วิภา, OPD">' + escapeHtml(staffText) + '</textarea>'
          + '</section>';
      }

      /* Local NVR6 & System Settings Drawer */
      if (showAgentDrawer) {
        var stg = settingsMeta && settingsMeta.storage ? settingsMeta.storage : null;
        var envSt = settingsMeta && settingsMeta.envStatus ? settingsMeta.envStatus : null;
        var lanList = settingsMeta && Array.isArray(settingsMeta.lanUrls) ? settingsMeta.lanUrls : [];
        var mbTxt = stg ? ((stg.totalBytes / (1024 * 1024)).toFixed(2) + ' MB (' + stg.eventCount + ' เคส · ' + stg.captureFiles + ' รูป)') : 'กำลังโหลด…';
        html += '<section class="scai-drawer">'
          + '<div class="scai-panel-head">'
          + '<b>⚙️ ตั้งค่าเครื่องกล้อง NVR6 &amp; ระบบ Local (บันทึกตรงลง config.json)</b>'
          + '<button type="button" class="scai-btn" data-scai="toggle-agent" style="min-height:28px;padding:0 10px;">ปิด</button>'
          + '</div>'
          + (settingsLoading ? '<div style="font-size:12px;color:var(--muted);">กำลังโหลดค่าปัจจุบันจากเครื่อง…</div>' : '')
          + '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:10px;">'
          + '<label style="display:flex;flex-direction:column;gap:4px;font-size:12px;color:var(--muted);"><span>NVR6 IP Address</span>'
          + '<input type="text" class="scai-input" data-scai="cfg-nvr-ip" value="' + escapeHtml(settingsDraft.nvrIp) + '" placeholder="192.168.25.205"></label>'
          + '<label style="display:flex;flex-direction:column;gap:4px;font-size:12px;color:var(--muted);"><span>RTSP Port</span>'
          + '<input type="number" class="scai-input" data-scai="cfg-rtsp-port" value="' + escapeHtml(settingsDraft.rtspPort) + '" min="1" max="65535"></label>'
          + '<label style="display:flex;flex-direction:column;gap:4px;font-size:12px;color:var(--muted);"><span>NVR Username</span>'
          + '<input type="text" class="scai-input" data-scai="cfg-nvr-user" value="' + escapeHtml(settingsDraft.nvrUser) + '" placeholder="admin"></label>'
          + '<label style="display:flex;flex-direction:column;gap:4px;font-size:12px;color:var(--muted);"><span>NVR Password ' + (settingsDraft.hasNvrPass ? '<b style="color:var(--ok);">(ตั้งไว้แล้ว — เว้นว่างเพื่อใช้รหัสเดิม)</b>' : '<b style="color:var(--warn);">(ยังไม่ได้ตั้ง)</b>') + '</span>'
          + '<input type="password" class="scai-input" data-scai="cfg-nvr-pass" value="' + escapeHtml(settingsDraft.nvrPass) + '" placeholder="' + (settingsDraft.hasNvrPass ? '•••••••• (เว้นว่าง = ใช้รหัสเดิม)' : 'ใส่รหัสผ่าน NVR6') + '" autocomplete="new-password"></label>'
          + '<label style="display:flex;flex-direction:column;gap:4px;font-size:12px;color:var(--muted);"><span>เก็บข้อมูล/รูปอัตโนมัติ (วัน)</span>'
          + '<input type="number" class="scai-input" data-scai="cfg-retention" value="' + escapeHtml(settingsDraft.retentionDays) + '" min="1" max="365"></label>'
          + '<label style="display:flex;flex-direction:column;gap:4px;font-size:12px;color:var(--muted);"><span>ความถี่ภาพสด (วินาที)</span>'
          + '<input type="number" step="0.1" class="scai-input" data-scai="cfg-preview-int" value="' + escapeHtml(settingsDraft.previewIntervalSec) + '" min="0.3" max="10"></label>'
          + '<label style="display:flex;flex-direction:column;gap:4px;font-size:12px;color:var(--muted);"><span>ชดเชยเวลา Playback NVR (ชม.)</span>'
          + '<input type="number" class="scai-input" data-scai="cfg-tz-shift" value="' + escapeHtml(settingsDraft.playbackTzShiftHours) + '" min="-12" max="12"></label>'
          + '</div>'
          + '<label style="display:inline-flex;align-items:center;gap:7px;font-size:12px;color:var(--text);font-weight:600;cursor:pointer;background:var(--accent-soft);border:1px solid var(--accent-line);padding:7px 11px;border-radius:9px;"><input type="checkbox" data-scai="cfg-incoming-only" ' + (settingsDraft.incomingOnly !== false ? 'checked' : '') + '> 🚗 จับเฉพาะรถที่ขับเข้ามาใหม่เท่านั้น (เมินรถที่จอดนิ่งอยู่แล้ว — กรอเร็วขึ้นและไม่ไล่จับรถจอดเดิม)</label>'
          + '<div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;padding-top:6px;border-top:1px solid var(--line);">'
          + '<button type="button" class="scai-btn primary" data-scai="cfg-save" ' + (settingsSaving ? 'disabled' : '') + '>' + (settingsSaving ? '⏳ กำลังบันทึก…' : '💾 บันทึกการตั้งค่า') + '</button>'
          + '<button type="button" class="scai-btn" data-scai="cfg-cleanup">🧹 ล้างไฟล์เก่าทันที</button>'
          + '<button type="button" class="scai-btn soft" data-scai="cfg-install-ai">📦 ตรวจ/ติดตั้งไลบรารี AI (Python 3.12)</button>'
          + '<span style="font-size:11.5px;color:var(--muted);margin-left:auto;">💾 พื้นที่ใช้งานในเครื่อง: <b style="color:var(--text);">' + escapeHtml(mbTxt) + '</b></span>'
          + '</div>'
          + '<div style="display:flex;flex-wrap:wrap;gap:10px 18px;font-size:11.5px;color:var(--muted);background:var(--panel-2);padding:8px 11px;border-radius:9px;">'
          + '<span>🌐 ลิงก์เปิดจากคอมในวง LAN: <b style="color:var(--text);font-family:monospace;">' + escapeHtml(lanList.join(' · ') || window.location.origin) + '</b></span>'
          + (envSt ? ('<span>🤖 สถานะ AI Engine: <b style="color:' + (envSt.aiReady ? 'var(--ok)' : 'var(--warn)') + ';">' + (envSt.aiReady ? 'พร้อมทำงาน (Python 3.12 + YOLO11 + EasyOCR)' : (envSt.pythonReady ? ('ยังขาด: ' + envSt.missingPackages.join(', ')) : 'ยังไม่มี Python 3.12 (จะติดตั้งให้อัตโนมัติเมื่อเริ่มงาน)')) + '</b></span>') : '')
          + '<span>☁️ ต้องการดูจากมือถือ/นอก รพ. ภายหลัง? ดูคู่มือ <code>CLOUDFLARE_TUNNEL_GUIDE.md</code></span>'
          + '</div>'
          + (function () {
            var tun = (settingsMeta && settingsMeta.tunnel) || { state: 'stopped', publicUrl: '', generatedPin: '', error: '' };
            var isRun = tun.state === 'online' || tun.state === 'starting' || tun.state === 'installing';
            var stBadge = tun.state === 'online'
              ? '<b style="color:var(--ok);">● ออนไลน์พร้อมรับเครื่องหลัก</b>'
              : (tun.state === 'installing'
                ? '<b style="color:var(--warn);">⏳ กำลังดาวน์โหลด cloudflared.exe ครั้งแรก…</b>'
                : (tun.state === 'starting'
                  ? '<b style="color:var(--warn);">⏳ กำลังเปิดอุโมงค์ Cloudflare…</b>'
                  : (tun.state === 'error'
                    ? '<b style="color:var(--danger);">✕ ' + escapeHtml(tun.error || 'เชื่อมต่อไม่สำเร็จ') + '</b>'
                    : '<span style="color:var(--muted);">ปิดอยู่</span>')));
            return '<div style="display:flex;flex-direction:column;gap:8px;padding:10px 12px;border:1px solid var(--line);border-radius:10px;background:var(--panel);">'
              + '<div style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px;">'
              + '<b style="font-size:12.5px;color:var(--text);">☁️ โหมดออนไลน์ข้ามวงเน็ต (Cloudflare Tunnel — กด 1 ปุ่ม / 0 โควต้า)</b>'
              + '<span style="font-size:11.5px;">สถานะ: ' + stBadge + '</span>'
              + '</div>'
              + (tun.publicUrl
                ? '<div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;background:var(--panel-2);padding:8px 10px;border-radius:8px;">'
                  + '<span style="font-size:12px;">🌐 ลิงก์สำหรับเครื่องหลัก: <b style="color:var(--accent);font-family:monospace;">' + escapeHtml(tun.publicUrl) + '</b></span>'
                  + (tun.generatedPin ? '<span style="font-size:12px;color:var(--ok);">🔑 PIN อัตโนมัติ: <b style="font-family:monospace;">' + escapeHtml(tun.generatedPin) + '</b></span>' : '')
                  + '<button type="button" class="scai-btn soft" data-scai="cfg-copy-tunnel" style="margin-left:auto;min-height:28px;padding:0 10px;">📋 คัดลอกลิงก์</button>'
                  + '</div>'
                : '')
              + '<div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;">'
              + (isRun
                ? '<button type="button" class="scai-btn" data-scai="cfg-stop-tunnel" style="color:var(--danger);border-color:var(--danger);" ' + (tunnelBusy ? 'disabled' : '') + '>⏹ ปิดลิงก์ออนไลน์</button>'
                : '<button type="button" class="scai-btn primary" data-scai="cfg-start-tunnel" ' + (tunnelBusy ? 'disabled' : '') + '>☁️ เปิดลิงก์ออนไลน์ทันที (1 คลิก)</button>')
              + '<input type="password" class="scai-input" data-scai="cfg-tunnel-token" style="flex:1;min-width:200px;" value="' + escapeHtml(settingsDraft.tunnelToken) + '" placeholder="' + (settingsDraft.hasTunnelToken ? '•••••••• (ตั้ง Token ลิงก์ถาวรไว้แล้ว)' : 'Cloudflare Tunnel Token (ไม่บังคับ — ใส่เมื่อต้องการลิงก์ถาวร)') + '" autocomplete="new-password">'
              + '<input type="url" class="scai-input" data-scai="cfg-tunnel-url" style="flex:1;min-width:190px;" value="' + escapeHtml(settingsDraft.tunnelCustomUrl) + '" placeholder="โดเมนถาวร เช่น https://cctv.yourdomain.com (ไม่บังคับ)">'
              + '</div>'
              + (settingsDraft.hasTunnelToken
                ? '<label style="display:inline-flex;align-items:center;gap:6px;font-size:11.5px;color:var(--danger);cursor:pointer;"><input type="checkbox" data-scai="cfg-clear-tunnel-token" ' + (settingsDraft.clearTunnelToken ? 'checked' : '') + '> ล้าง Tunnel Token (กลับไปใช้ Quick Tunnel อัตโนมัติ)</label>'
                : '')
              + '</div>';
          })()
          + '<div style="display:flex;flex-direction:column;gap:8px;padding:10px 12px;border:1px solid var(--line);border-radius:10px;background:var(--panel);">'
          + '<div style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px;">'
          + '<b style="font-size:12.5px;color:var(--text);">🔄 อัปเดตโปรแกรมระยะไกล (0 โควต้า Cloud — ไม่ลบ config.json และข้อมูลเดิม)</b>'
          + '<span style="font-size:11.5px;color:var(--muted);">เวอร์ชันปัจจุบัน: <b style="color:var(--text);">v' + escapeHtml((settingsMeta && settingsMeta.version) || '1.5.4-local') + '</b></span>'
          + '</div>'
          + '<div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;">'
          + '<button type="button" class="scai-btn soft" data-scai="cfg-upload-zip" ' + (updateBusy ? 'disabled' : '') + '>📦 อัปโหลดไฟล์ .zip อัปเดตผ่าน LAN</button>'
          + '<input type="url" class="scai-input" data-scai="cfg-update-url" style="flex:1;min-width:240px;" value="' + escapeHtml(settingsDraft.updateManifestUrl) + '" placeholder="https://github.com/<user>/<repo>/releases/latest/download/manifest.json">'
          + '<button type="button" class="scai-btn" data-scai="cfg-check-update" ' + (updateBusy ? 'disabled' : '') + '>🔍 ตรวจหาเวอร์ชันใหม่</button>'
          + (updateInfo && updateInfo.zipUrl
            ? '<button type="button" class="scai-btn primary" data-scai="cfg-apply-update" ' + (updateBusy ? 'disabled' : '') + '>⬆️ อัปเดตเป็น v' + escapeHtml(updateInfo.latestVersion) + '</button>'
            : '')
          + '</div>'
          + (updateStatusMsg ? '<div style="font-size:12px;color:var(--text);background:var(--panel-2);padding:6px 10px;border-radius:7px;">' + escapeHtml(updateStatusMsg) + '</div>' : '')
          + '</div>'
          + '<div style="display:flex;flex-direction:column;gap:8px;padding:10px 12px;border:1px solid var(--line);border-radius:10px;background:var(--panel);">'
          + '<b style="font-size:12.5px;color:var(--text);">💾 โหมดดูดสมอง AI อัตโนมัติลงดิสก์ (ใช้เฉพาะเมื่อรันโปรแกรมบนเครื่องคอนโทรล 24 ชม.)</b>'
          + '<div style="font-size:11.5px;color:var(--muted);">ถ้าเปิดหน้าเว็บทิ้งไว้ ระบบจะเก็บลง IndexedDB ของเบราว์เซอร์อัตโนมัติทุก 10 นาทีอยู่แล้ว ช่องนี้ไว้ใช้เมื่อต้องการให้ไฟล์ SQLite ดูดเก็บลงดิสก์แม้ปิดหน้าเว็บ</div>'
          + '<div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;">'
          + '<input type="url" class="scai-input" data-scai="cfg-brain-source-url" style="flex:1;min-width:240px;" value="' + escapeHtml(settingsDraft.brainSyncSourceUrl || '') + '" placeholder="เช่น http://192.168.25.252:8088 หรือลิงก์เครื่องกล้องถาวร">'
          + '<label style="font-size:11.5px;color:var(--muted);display:inline-flex;align-items:center;gap:5px;">ทุก <input type="number" min="1" max="1440" class="scai-input" data-scai="cfg-brain-interval-min" style="width:64px;" value="' + escapeHtml(settingsDraft.brainSyncIntervalMin || 10) + '"> นาที</label>'
          + '</div>'
          + '</div>'
          + '</section>';
      }

      /* 1.5 Live Camera AI Feed + Web Remote Control + Scrub Bar + 18-Cam Wall + AI Decision Audit */
      var demoTimeline = demoMode ? [
        { seq: 101, cam: 'FD-OD-1-1 (D1)', camId: 'FD-OD-1-1', clipTime: '06:10:05', capturedAt: Date.now() - 240000, cars: 0, persons: 0, speed: 16, speedMode: 'auto', aiReason: '⚡ ลานว่าง 95 วิ → AI กรอ x16', img: makeHudPlaceholderSvg('car', 'FD-OD-1-1', 'ลานว่าง · กรอ x16', '06:10:05') },
        { seq: 102, cam: 'FD-OD-2-1 (D10)', camId: 'FD-OD-2-1', clipTime: '06:12:40', capturedAt: Date.now() - 180000, cars: 1, persons: 0, speed: 1, speedMode: 'auto', aiReason: '🚗 พบรถ 1 คันขณะกรอ x16 → ย้อนกลับ 12 วิ ชะลอ x1 อ่านป้าย', img: makeHudPlaceholderSvg('car', 'FD-OD-2-1', 'ฉจ 8794', '06:12:40') },
        { seq: 103, cam: 'FD-OD-2-7 (D16)', camId: 'FD-OD-2-7', clipTime: '06:13:02', capturedAt: Date.now() - 120000, cars: 1, persons: 1, speed: 1, speedMode: 'auto', aiReason: '🚗 พบรถ 1 คัน + คนลงจากรถ → คง x1 บันทึก 2 ช็อต', img: demoLf ? demoLf.img : makeHudPlaceholderSvg('person', 'FD-OD-2-7', 'ฉจ 8794', '06:13:02') },
        { seq: 104, cam: 'FD-OD-2-7 (D16)', camId: 'FD-OD-2-7', clipTime: '06:13:20', capturedAt: Date.now() - 60000, cars: 0, persons: 0, speed: 2, speedMode: 'auto', aiReason: '⚡ ลานว่าง 12 วิ → AI เร่งเป็น x2', img: makeHudPlaceholderSvg('car', 'FD-OD-2-7', 'ว่าง · กรอ x2', '06:13:20') },
        { seq: 105, cam: 'FD-OD-5-2 (D27)', camId: 'FD-OD-5-2', clipTime: '06:14:15', capturedAt: Date.now() - 20000, cars: 0, persons: 0, speed: 8, speedMode: 'auto', aiReason: '⚡ ลานว่าง 48 วิ → AI กรอ x8', img: makeHudPlaceholderSvg('car', 'FD-OD-5-2', 'ว่าง · กรอ x8', '06:14:15') }
      ] : [];
      var demoCamMap = {};
      if (demoMode) {
        demoTimeline.forEach(function (f) { demoCamMap[f.camId] = f; });
        demoCamMap['FD-OD-1-6'] = { seq: 106, cam: 'FD-OD-1-6 (D6)', camId: 'FD-OD-1-6', clipTime: '06:14:10', cars: 1, persons: 1, speed: 1, speedMode: 'auto', aiReason: '🚗 พบรถ กข 4521 → ชะลอ x1', img: makeHudPlaceholderSvg('person', 'FD-OD-1-6', 'กข 4521', '06:14:10') };
      }
      var demoDecisions = demoMode ? [
        { time: '06:10:05', cam: 'FD-OD-1-1 (D1)', camId: 'FD-OD-1-1', prevSpeed: 8, speed: 16, cars: 0, persons: 0, action: 'speed_up', reason: '⚡ ลานว่าง 95 วิ → AI กรอ x16', frameSeq: 101 },
        { time: '06:12:40', cam: 'FD-OD-2-1 (D10)', camId: 'FD-OD-2-1', prevSpeed: 16, speed: 1, cars: 1, persons: 0, action: 'rewind_slow', reason: '🚗 พบรถ 1 คันขณะกรอ x16 → ย้อนกลับ 12 วิ ชะลอ x1 อ่านป้าย', frameSeq: 102 },
        { time: '06:13:02', cam: 'FD-OD-2-7 (D16)', camId: 'FD-OD-2-7', prevSpeed: 1, speed: 1, cars: 1, persons: 1, action: 'inspect', reason: '🚗 ยืนยันคนลงจากรถ ฉจ 8794 → เก็บหลักฐานครบ 2 ช็อต', frameSeq: 103 },
        { time: '06:14:15', cam: 'FD-OD-5-2 (D27)', camId: 'FD-OD-5-2', prevSpeed: 4, speed: 8, cars: 0, persons: 0, action: 'speed_up', reason: '⚡ ลานว่าง 48 วิ → AI กรอ x8', frameSeq: 105 }
      ] : [];

      var effTimeline = demoMode ? demoTimeline : timelineFrames;
      var effCamFrames = demoMode ? demoCamMap : camFrames;
      var effDecisions = demoMode ? demoDecisions : aiDecisions;
      var scrubbedFrame = null;
      var scrubIdx = effTimeline.length ? (effTimeline.length - 1) : 0;
      if (scrubSeq !== null && effTimeline.length) {
        for (var ti = 0; ti < effTimeline.length; ti++) {
          if (Number(effTimeline[ti].seq) === Number(scrubSeq)) {
            scrubbedFrame = effTimeline[ti];
            scrubIdx = ti;
            break;
          }
        }
      }

      var lf = scrubbedFrame || (demoMode ? demoLf : liveFrame);
      var lfSpeed = Number((lf && (lf.speed || lf.currentSpeed)) || (effAg && effAg.currentSpeed) || 1);
      var lfSpdMode = (lf && lf.speedMode) || (effAg && effAg.speedMode) || remoteSpeedMode || 'auto';
      var lfAiReason = (lf && lf.aiReason) || (effAg && effAg.aiReason) || '';
      var isPaused = !!(runtimeControl && runtimeControl.paused);
      var isPlaybackRunning = demoMode || (agRunning && effAg && effAg.mode === 'playback');
      var lfAgeSec = lf && lf.updatedAt ? Math.max(0, Math.round((Date.now() - Number(lf.updatedAt)) / 1000)) : 999999;
      var lfAgeTxt = scrubbedFrame ? ('เฟรมย้อนหลัง #' + scrubbedFrame.seq) : (demoMode ? 'พรีวิวจำลองทุก 2 วิ' : (!lf ? '' : (lfAgeSec < 60 ? ('อัปเดต ' + lfAgeSec + ' วิที่แล้ว') : lfAgeSec < 3600 ? ('อัปเดต ' + Math.round(lfAgeSec / 60) + ' นาทีที่แล้ว') : ('เวลา ' + formatTime(lf.capturedAt) + ' น.'))));
      var cmdAcked = !!(agentCommand && ag && ag.lastCmdId && ag.lastCmdId === agentCommand.id);
      var cmdAgeSec = agentCommand && agentCommand.createdAt ? Math.max(0, Math.round((Date.now() - Number(agentCommand.createdAt)) / 1000)) : 999999;
      var pbRangeMin = calcRangeMinutes(remoteStart, remoteEnd);
      var watchedCamsCount = Object.keys(effCamFrames).length;
      var totalCamCount = (CAMERAS && CAMERAS.length) || 36;

      html += '<section class="scai-panel">'
        + '<div class="scai-panel-head">'
        + '<div><b style="font-size:14.5px;color:var(--text);">📡 จอสดจากกล้อง NVR6 &amp; รีโมตสั่งงานเครื่องกล้อง</b>'
        + '<span style="font-size:12px;color:var(--muted);margin-left:8px;">' + (demoMode ? ('กำลังแสดงพรีวิวตัวอย่าง (ทดสอบแถบกรอ + จับตา ' + totalCamCount + ' กล้อง + ตรวจสอบ AI ได้เลย)') : 'AI กรอเร็วเมื่อว่าง · ชะลอ x1 & ย้อนเช็กเมื่อเจอรถ · ตรวจสอบย้อนหลังได้ทุกช็อต') + '</span></div>'
        + '<div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;">'
        + '<button type="button" class="scai-btn ' + (monitorView === 'single' ? 'primary' : '') + '" data-scai="monitor-view" data-view="single" style="min-height:29px;padding:0 10px;">📺 จอหลัก + แถบกรอ</button>'
        + '<button type="button" class="scai-btn ' + (monitorView === 'grid' ? 'primary' : '') + '" data-scai="monitor-view" data-view="grid" style="min-height:29px;padding:0 10px;">🔲 จับตาดูครบ ' + totalCamCount + ' กล้อง (<span data-scai-live="wall-count">' + watchedCamsCount + '/' + totalCamCount + '</span>)</button>'
        + (lf && lf.img && monitorView === 'single' ? '<button type="button" class="scai-btn soft" data-scai="zoom-live" style="min-height:29px;padding:0 10px;">🔍 ขยายจอ</button>' : '')
        + '</div></div>';

      if (monitorView === 'grid') {
        html += '<div class="scai-wall-grid">';
        CAMERAS.forEach(function (c) {
          var cf = effCamFrames[c.id] || null;
          var hasHot = !!(cf && (cf.cars > 0 || cf.persons > 0));
          var cSpd = cf ? (Number(cf.speed) || 1) : 0;
          var roleShort = c.role === 'plate' ? 'ป้าย' : (c.role === 'hybrid' ? 'ผสม' : 'จอด');
          html += '<div class="scai-wall-card ' + (hasHot ? 'is-hot' : '') + '" data-scai="wall-focus" data-cam="' + escapeHtml(c.id) + '">'
            + '<div class="scai-wall-thumb" data-scai-wall-thumb="' + escapeHtml(c.id) + '">'
            + (cf && cf.img
              ? '<img data-scai-wall-img="' + escapeHtml(c.id) + '" src="' + escapeHtml(cf.img) + '" alt="' + escapeHtml(c.id) + '">'
              : '<span data-scai-wall-ph="1">📡 รอภาพจาก D' + c.ch + ' (' + escapeHtml(roleShort) + ')</span>')
            + '<span class="scai-wall-badge">D' + c.ch + ' · ' + escapeHtml(c.id) + '</span>'
            + '<span data-scai-live="wall-badge-' + escapeHtml(c.id) + '" class="scai-wall-badge ' + (hasHot ? 'car' : 'spd') + '" style="display:' + (cf ? 'inline-block' : 'none') + ';">' + (cf ? (hasHot ? ('🚗 ' + cf.cars + ' · x1') : ('⚡ x' + cSpd)) : '') + '</span>'
            + '</div>'
            + '<div class="scai-wall-meta">'
            + '<span style="font-weight:600;color:var(--text);">' + escapeHtml(c.zone) + '</span>'
            + '<span data-scai-live="wall-time-' + escapeHtml(c.id) + '" style="color:var(--muted);font-family:monospace;">' + escapeHtml(cf && cf.clipTime ? cf.clipTime : roleShort) + '</span>'
            + '</div></div>';
        });
        html += '</div>';
      } else {
        html += '<div class="scai-live-grid">'
          + '<div class="scai-live-col">'
          + '<div class="scai-live-screen" ' + (lf && lf.img ? 'data-scai="zoom-live"' : 'style="cursor:default;"') + '>';

        if (lf && lf.img) {
          var lfHudEta = (!scrubbedFrame && lf.etaSec > 0) ? (' · เหลือ ~' + formatDurationThai(lf.etaSec)) : '';
          var lfHudPct = (!scrubbedFrame && lf.progressPct > 0) ? (' · ' + lf.progressPct + '%') : '';
          var lfHudSeq = ((lf.frameSeq || lf.seq) > 0) ? (' #' + (lf.frameSeq || lf.seq)) : '';
          var spdBadgeTxt = isPaused ? '⏸ พักอยู่' : ((lfSpdMode === 'auto' ? '🤖 AI ' : '⚡ ') + (lfSpeed > 1 ? ('กรอ x' + lfSpeed) : 'ชะลอ x1'));
          html += '<img data-scai="live-img" src="' + escapeHtml(lf.img) + '" alt="ภาพสดจากกล้อง NVR6 พร้อมกรอบ AI">'
            + '<div class="scai-live-top">'
            + '<span data-scai-live="live-cam-pill" class="scai-live-pill ' + (scrubbedFrame ? '' : 'ok') + '">● ' + (scrubbedFrame ? 'ย้อนดูเฟรม' : (demoMode ? 'จำลองสด' : 'LIVE')) + escapeHtml(lfHudSeq) + ' · ' + escapeHtml(lf.cam || 'NVR6') + '</span>'
            + '<span class="scai-live-pill" data-scai="live-speed-pill">' + escapeHtml(spdBadgeTxt) + ' · 🚗 ' + (lf.cars || 0) + ' · 🚶 ' + (lf.persons || 0) + '</span>'
            + '</div>'
            + '<div class="scai-screen-foot">'
            + '<span class="scai-screen-pill" data-scai="live-meta">🕒 ' + escapeHtml(lf.clipTime ? ('คลิป ' + lf.clipTime + ' น.') : (formatTime(lf.capturedAt) + ' น.')) + escapeHtml(lfHudPct + lfHudEta) + ' · ' + escapeHtml(lfAgeTxt) + '</span>'
            + '<span class="scai-screen-pill">คลิกเพื่อขยาย</span>'
            + '</div>';
        } else {
          html += '<div class="scai-live-empty">'
            + '<span style="font-size:28px;">📡</span>'
            + '<b style="color:var(--text);font-size:13.5px;">จอภาพสดจากกล้อง NVR6 (AI กรอเร็วอัตโนมัติ · ชะลอเมื่อเจอรถ)</b>'
            + '<span style="max-width:420px;line-height:1.5;">เลือกช่วงเวลา·ภารกิจ·กล้องด้านขวา กด <b>▶ สั่งเครื่องกล้องเริ่มทำงาน</b> — AI จะกรอข้ามช่วงว่าง x2→x16 เอง และชะลอ x1 + ย้อนเช็กทันทีเมื่อพบรถ</span>'
            + '<div class="scai-live-steps">'
            + '<span class="scai-live-step">① AI กรอเร็วเมื่อว่าง</span>'
            + '<span class="scai-live-step">② ชะลอ x1 + ย้อน 12 วิเมื่อพบรถ</span>'
            + '<span class="scai-live-step">③ ลากแถบกรอไป-กลับตรวจสอบได้</span>'
            + '</div></div>';
        }
        html += '</div>';

        /* Interactive Scrub Bar + NVR6 Rewind / Fast-Forward Controls */
        html += '<div class="scai-scrub-bar">'
          + '<div class="scai-scrub-controls">'
          + '<span style="font-size:11.5px;font-weight:700;color:var(--text);margin-right:2px;">🎬 กรอไป-กลับ:</span>'
          + '<button type="button" class="scai-scrub-btn" data-scai="ctrl-seek" data-delta="-60" ' + (!isPlaybackRunning ? 'disabled' : '') + ' title="สั่ง NVR6 ย้อนกลับ 1 นาที">⏪ -1 นาที</button>'
          + '<button type="button" class="scai-scrub-btn" data-scai="ctrl-seek" data-delta="-15" ' + (!isPlaybackRunning ? 'disabled' : '') + ' title="สั่ง NVR6 ย้อนกลับ 15 วินาที">◀ -15 วิ</button>'
          + '<button type="button" class="scai-scrub-btn ' + (isPaused ? 'active' : '') + '" data-scai="ctrl-pause" ' + (!agRunning && !demoMode ? 'disabled' : '') + '>' + (isPaused ? '▶ เล่นต่อ' : '⏸ พัก') + '</button>'
          + '<button type="button" class="scai-scrub-btn" data-scai="ctrl-seek" data-delta="15" ' + (!isPlaybackRunning ? 'disabled' : '') + ' title="สั่ง NVR6 ข้ามไปหน้า 15 วินาที">▶ +15 วิ</button>'
          + '<button type="button" class="scai-scrub-btn" data-scai="ctrl-seek" data-delta="60" ' + (!isPlaybackRunning ? 'disabled' : '') + ' title="สั่ง NVR6 ข้ามไปหน้า 1 นาที">⏩ +1 นาที</button>'
          + (scrubbedFrame ? '<button type="button" class="scai-scrub-btn live-back" data-scai="scrub-live" style="margin-left:auto;">🔴 กลับไปดูสด</button>' : '')
          + '</div>';
        if (effTimeline.length > 0) {
          var curF = effTimeline[scrubIdx] || effTimeline[effTimeline.length - 1];
          html += '<input type="range" class="scai-scrub-range" data-scai="scrub-range" min="0" max="' + (effTimeline.length - 1) + '" value="' + scrubIdx + '">'
            + '<div data-scai-live="scrub-info" style="display:flex;flex-wrap:wrap;justify-content:space-between;gap:6px;font-size:11px;color:var(--muted);">'
            + '<span>เฟรม <b>' + (scrubIdx + 1) + '/' + effTimeline.length + '</b> · ' + escapeHtml(curF.cam || '') + ' · <b>' + escapeHtml(curF.clipTime || '') + '</b></span>'
            + '<span style="color:var(--accent);font-weight:600;">' + escapeHtml(curF.aiReason || lfAiReason || ('สปีด x' + (curF.speed || 1))) + '</span>'
            + '</div>';
        } else {
          html += '<div style="font-size:11px;color:var(--muted);">เมื่อเริ่มสแกน แถบเลื่อนเฟรมย้อนหลัง 120 ช็อตล่าสุดจะปรากฏตรงนี้ให้ลากกรอไป-กลับตรวจสอบได้ทันที</div>';
        }
        html += '</div></div>';
      }

      if (monitorView === 'single') {
        html += '<div class="scai-remote-box">'
          + '<div style="display:flex;flex-direction:column;gap:10px;">'
          + '<div><div class="scai-step-head"><span class="scai-step-num">1</span><span>ช่วงเวลา &amp; แหล่งภาพ</span></div>'
          + '<div class="scai-remote-pills" style="margin-top:6px;">'
        + '<button type="button" class="scai-remote-pill ' + (remoteMode === 'playback' ? 'active' : '') + '" data-scai="remote-mode" data-mode="playback">⏪ สแกนย้อนหลัง (เก็บภาพเป็นงาน)</button>'
        + '<button type="button" class="scai-remote-pill ' + (remoteMode === 'live' ? 'active' : '') + '" data-scai="remote-mode" data-mode="live">📡 ดูสด (รายงานข้อความ)</button>'
        + '<button type="button" class="scai-remote-pill ' + (remoteMode === 'study' ? 'active' : '') + '" data-scai="remote-mode" data-mode="study">🧠 เฝ้าเรียนรู้ 24 ชม. (ข้อความ)</button>'
        + '<button type="button" class="scai-remote-pill ' + (remoteMode === 'test' ? 'active' : '') + '" data-scai="remote-mode" data-mode="test">📸 ภาพสด 1 เฟรม</button>'
        + '</div>';

      if (remoteMode === 'playback') {
        html += '<div style="display:flex;flex-wrap:wrap;gap:6px;margin-top:7px;align-items:center;">'
          + '<input type="date" data-scai="remote-date" class="scai-input" value="' + escapeHtml(remoteDate) + '" style="min-height:31px;width:136px;">'
          + '<input type="time" data-scai="remote-start" class="scai-input" value="' + escapeHtml(remoteStart) + '" style="min-height:31px;width:94px;">'
          + '<span style="font-size:12px;color:var(--muted);">ถึง</span>'
          + '<input type="time" data-scai="remote-end" class="scai-input" value="' + escapeHtml(remoteEnd) + '" style="min-height:31px;width:94px;">'
          + (pbRangeMin > 0 ? '<span style="font-size:11.5px;font-weight:700;color:var(--accent);">รวม ' + pbRangeMin + ' นาที</span>' : '')
          + '</div>'
          + '<div class="scai-shift-pills">'
          + [
              { s: '06:00', e: '08:00', l: 'เช้า 06–08' },
              { s: '08:00', e: '12:00', l: 'สาย 08–12' },
              { s: '12:00', e: '17:00', l: 'บ่าย 12–17' },
              { s: '17:00', e: '20:00', l: 'เย็น 17–20' }
            ].map(function (sh) {
              var actSh = remoteStart === sh.s && remoteEnd === sh.e;
              return '<button type="button" class="scai-shift-pill ' + (actSh ? 'active' : '') + '" data-scai="remote-shift" data-start="' + sh.s + '" data-end="' + sh.e + '">' + sh.l + '</button>';
            }).join('')
          + '</div>'
          + '<div class="scai-shift-pills" style="align-items:center;margin-top:6px;">'
          + '<span style="font-size:11px;color:var(--muted);font-weight:700;">⚡ สปีดกรอ:</span>'
          + [
              { v: 'auto', l: '🤖 AI อัตโนมัติ (กรอ→ชะลอเมื่อเจอรถ)' },
              { v: '1', l: 'x1' },
              { v: '2', l: 'x2' },
              { v: '4', l: 'x4' },
              { v: '8', l: 'x8' },
              { v: '16', l: 'x16' }
            ].map(function (sp) {
              return '<button type="button" class="scai-shift-pill ' + (remoteSpeedMode === sp.v ? 'active' : '') + '" data-scai="remote-speed" data-speed="' + sp.v + '">' + sp.l + '</button>';
            }).join('')
          + '</div>';
      }
      html += '</div>';

      if (remoteMode !== 'test') {
        html += '<div><div class="scai-step-head"><span class="scai-step-num">2</span><span>ภารกิจ AI (โหมดตรวจจับ)</span></div>'
          + '<div class="scai-remote-pills" style="margin-top:6px;">'
          + '<button type="button" class="scai-remote-pill ' + (remoteMission === 'plate_person' ? 'active' : '') + '" data-scai="remote-mission" data-mission="plate_person">🚗 จับทะเบียน + คนลงจากรถ</button>'
          + '<button type="button" class="scai-remote-pill ' + (remoteMission === 'plate_only' ? 'active' : '') + '" data-scai="remote-mission" data-mission="plate_only">🪪 จับป้ายทะเบียน</button>'
          + '<button type="button" class="scai-remote-pill ' + (remoteMission === 'person_only' ? 'active' : '') + '" data-scai="remote-mission" data-mission="person_only">🚶 จับบุคคล</button>'
          + '</div>';
        if (remoteMission === 'person_only') {
          html += '<div class="scai-shift-pills" style="align-items:center;">'
            + '<span style="font-size:11px;color:var(--muted);font-weight:600;">👕 สีเสื้อ:</span>'
            + ['', 'ดำ', 'ขาว', 'แดง', 'น้ำเงิน', 'เขียว', 'เหลือง'].map(function (col) {
                return '<button type="button" class="scai-shift-pill ' + (remoteTargetColor === col ? 'active' : '') + '" data-scai="remote-target-color" data-color="' + col + '">' + (col || 'ทุกสี') + '</button>';
              }).join('')
            + '</div>';
        } else {
          html += '<input type="text" data-scai="remote-target-plate" class="scai-input" value="' + escapeHtml(remoteTargetPlate) + '" placeholder="🎯 ตามหาทะเบียนเฉพาะ (ไม่บังคับ เช่น 8794)" style="margin-top:6px;width:100%;min-height:31px;font-size:12px;">';
        }
        html += '</div>';
      }

      html += '<div><div class="scai-step-head"><span class="scai-step-num">' + (remoteMode === 'test' ? '2' : '3') + '</span><span>เลือกกล้องที่ให้ AI ดู</span></div>';
      if (remoteMode !== 'test') {
        html += '<div class="scai-remote-pills" style="margin-top:6px;">'
          + '<button type="button" class="scai-remote-pill ' + (remotePreset === 'all' ? 'active' : '') + '" data-scai="remote-preset" data-preset="all">ครบทั้งหมด (' + CAMERAS.length + ' กล้อง · AI แบ่งมุมเอง)</button>'
          + '<button type="button" class="scai-remote-pill ' + (remotePreset === 'hybrid' ? 'active' : '') + '" data-scai="remote-preset" data-preset="hybrid">ผสม ป้าย+จอด (' + camByRole.hybrid.length + ')</button>'
          + '<button type="button" class="scai-remote-pill ' + (remotePreset === 'plate' ? 'active' : '') + '" data-scai="remote-preset" data-preset="plate">จับป้าย (' + camByRole.plate.length + ')</button>'
          + (camByRole.person.length ? ('<button type="button" class="scai-remote-pill ' + (remotePreset === 'person' ? 'active' : '') + '" data-scai="remote-preset" data-preset="person">จับบุคคล (' + camByRole.person.length + ')</button>') : '')
          + '<button type="button" class="scai-remote-pill ' + (remotePreset === 'one' ? 'active' : '') + '" data-scai="remote-preset" data-preset="one">1 กล้อง</button>'
          + '</div>';
      }
      var camDisc = (cameraNode && cameraNode.cameraDiscovery) || null;
      html += '<div style="margin-top:6px;display:flex;flex-wrap:wrap;align-items:center;gap:8px;">'
        + '<button type="button" class="scai-btn" data-scai="discover-cameras" style="min-height:28px;font-size:11.5px;padding:0 10px;" ' + (demoMode || (camDisc && camDisc.running) ? 'disabled' : '') + '>'
        + ((camDisc && camDisc.running) ? '⏳ กำลังสแกนกล้อง & แบ่งมุม…' : '🔄 สแกนกล้องทั้งหมดใน NVR6 + แบ่งมุมอัตโนมัติ')
        + '</button>'
        + ((camDisc && (camDisc.error || camDisc.progress))
          ? ('<span style="font-size:11px;color:' + (camDisc.error ? 'var(--danger)' : 'var(--muted)') + ';">' + escapeHtml(camDisc.error || camDisc.progress) + '</span>')
          : '')
        + '</div>';
      if (remoteMode === 'test' || remotePreset === 'one') {
        html += '<select data-scai="remote-cam" class="scai-input" style="margin-top:6px;width:100%;min-height:33px;">'
          + CAMERAS.map(function (c) {
              return '<option value="' + escapeHtml(c.id) + '" ' + (remoteCam === c.id ? 'selected' : '') + '>D' + c.ch + ' · ' + escapeHtml(c.id) + ' (' + escapeHtml(c.zone) + ' · ' + escapeHtml(c.label) + ')</option>';
            }).join('')
          + '</select>';
      }
      var selCamCount = remoteMode === 'test' ? 1 : (resolveRemoteCameras(remotePreset, remoteCam).length || CAMERAS.length);
      html += '</div>'
        + '<div style="font-size:11.5px;line-height:1.5;color:var(--text);background:var(--accent-soft);border:1px solid var(--accent-line);border-radius:9px;padding:7px 10px;">'
        + escapeHtml(estimateJobTiming(remoteMode, selCamCount, pbRangeMin, remoteMission))
        + '</div></div>';

      html += '<div style="display:flex;flex-direction:column;gap:7px;padding-top:8px;border-top:1px solid var(--line);">'
        + '<div style="display:flex;flex-wrap:wrap;gap:7px;">'
        + '<button type="button" class="scai-btn primary" data-scai="remote-start-btn" style="flex:1;" ' + (cmdSending || demoMode ? 'disabled' : '') + '>'
        + (demoMode ? '🧪 กำลังแสดงพรีวิวตัวอย่าง' : (cmdSending ? '⏳ กำลังส่งคำสั่ง…' : (remoteMode === 'test' ? '📸 ดึงภาพสดจากกล้องนี้' : '▶ สั่งเครื่องกล้องเริ่มทำงาน')))
        + '</button>'
        + '<button type="button" class="scai-btn danger" data-scai="remote-stop-btn" ' + (cmdSending || demoMode ? 'disabled' : '') + '>⏹ หยุด</button>'
        + '</div>'
        + '<div style="font-size:11.5px;color:var(--muted);">'
        + (demoMode
          ? '<span style="color:var(--warn);">🧪 โหมดพรีวิวจำลอง (ไม่ส่งคำสั่งไปเครื่องจริง) — กด "ปิดพรีวิวตัวอย่าง" เพื่อใช้งานจริง</span>'
          : (agentCommand && cmdAgeSec < 300
            ? (cmdAcked
              ? '<span style="color:var(--ok);font-weight:600;">✓ เครื่อง ' + escapeHtml((ag && ag.host) || 'กล้อง') + ' รับคำสั่งล่าสุดแล้ว</span>'
              : '<span style="color:var(--accent);font-weight:600;">⏳ กำลังเริ่มการทำงานบนเครื่องกล้อง…</span>')
            : (agOnline
              ? '<span style="color:var(--ok);">● เครื่อง ' + escapeHtml((ag && ag.host) || 'กล้อง') + ' ออนไลน์พร้อมรับคำสั่งทันที</span>'
              : '<span>💡 เปิดแอป <b>START_SOC_AI</b> ค้างไว้ที่เครื่องกล้องเพื่อให้รับคำสั่งจากเว็บได้ตลอด</span>')))
        + '</div></div></div></div>';
      }

      /* One-by-One Vehicle Hunt Queue Strip (Entry Stakeout -> Targeted Parking Rewind) */
      var effHuntQueue = demoMode
        ? {
            total: 3, done: 1, captured: 1, currentId: 'hunt_2',
            items: [
              { id: 'hunt_1', plate: 'ฉจ 8794', entryCam: 'FD-OD-2-1', zone: 'Z2', entryTime: '06:12:10', status: 'captured', parkCam: 'FD-OD-2-4' },
              { id: 'hunt_2', plate: 'กข 4521', entryCam: 'FD-OD-2-1', zone: 'Z2', entryTime: '06:12:14', status: 'hunting', parkCam: '' },
              { id: 'hunt_3', plate: 'ขค 9012', entryCam: 'FD-OD-5-2', zone: 'Z5', entryTime: '06:12:19', status: 'queued', parkCam: '' }
            ]
          }
        : (ag && ag.huntQueue && ag.huntQueue.total > 0 ? ag.huntQueue : null);
      if (effHuntQueue && effHuntQueue.total > 0) {
        html += '<div class="scai-relay-bar" style="margin-top:10px;">'
          + '<span data-scai-live="hunt-head" style="font-weight:700;color:var(--accent);">🎯 คิวไล่จับทีละคัน (ดักป้าย→เจาะลานจอด ' + effHuntQueue.captured + '/' + effHuntQueue.total + ' คัน):</span>'
          + '<span data-scai-live="hunt-pills" style="display:inline-flex;flex-wrap:wrap;gap:6px;">'
          + (effHuntQueue.items || []).slice(0, 8).map(function (it, idx) {
              var icon = it.status === 'captured' ? '✓' : (it.status === 'hunting' ? '⏪ กำลังไล่จับ' : (it.status === 'missed' ? '–' : '⏳ รอคิว'));
              var cls = it.status === 'captured' ? 'ok' : (it.status === 'hunting' ? 'warn' : 'info');
              return '<span class="scai-proof-pill ' + cls + '">#' + (idx + 1) + ' ' + escapeHtml(it.plate) + ' (' + escapeHtml(it.entryTime || it.entryCam) + ') · ' + icon + (it.parkCam ? (' ' + escapeHtml(it.parkCam)) : '') + '</span>';
            }).join('')
          + '</span></div>';
      }

      /* Verifiable AI Decision Audit Trail */
      if (effDecisions.length > 0 || agRunning || demoMode) {
        html += '<div class="scai-audit-box">'
          + '<div style="display:flex;align-items:center;justify-content:space-between;gap:8px;">'
          + '<b style="font-size:12px;color:var(--text);">🔎 บันทึกการตัดสินใจ AI (ตรวจสอบย้อนหลัง · <span data-scai-live="audit-count">' + effDecisions.length + '</span> รายการ)</b>'
          + '<button type="button" class="scai-scrub-btn" data-scai="toggle-audit">' + (showAuditLog ? 'ซ่อน' : 'แสดง') + '</button>'
          + '</div>';
        if (showAuditLog) {
          html += '<div class="scai-audit-list" data-scai-live="audit-list" data-count="' + effDecisions.length + '">'
            + (!effDecisions.length
              ? '<div style="font-size:11.5px;color:var(--muted);">ยังไม่มีเหตุการณ์เปลี่ยนสปีด — เมื่อ AI กรอเร็ว (x2–x16) หรือชะลอ x1 เมื่อเจอรถ จะบันทึกไว้ให้กดตรวจสอบภาพทุกจังหวะ</div>'
              : effDecisions.slice().reverse().slice(0, 30).map(function (d) {
                  var isSlow = d.action === 'rewind_slow' || d.action === 'slow_down' || d.speed === 1;
                  var spdTag = (d.prevSpeed && d.prevSpeed !== d.speed) ? ('x' + d.prevSpeed + ' → x' + d.speed) : ('x' + (d.speed || 1));
                  return '<div class="scai-audit-row">'
                    + '<span style="font-family:monospace;font-weight:700;color:var(--text);">' + escapeHtml(d.time || '') + '</span>'
                    + '<span class="scai-proof-pill ' + (isSlow ? 'ok' : 'info') + '">' + escapeHtml(spdTag) + '</span>'
                    + '<span style="font-weight:600;color:var(--muted);">' + escapeHtml(d.cam || d.camId || '') + '</span>'
                    + '<span style="flex:1;color:var(--text);">' + escapeHtml(d.reason || '') + '</span>'
                    + (d.frameSeq > 0 ? '<button type="button" class="scai-scrub-btn" data-scai="audit-jump" data-seq="' + d.frameSeq + '">👁 ดูเฟรมนี้</button>' : '')
                    + '</div>';
                }).join(''))
            + '</div>';
        }
        html += '</div>';
      }

      /* Cooperative 18-Camera Live Relay Strip (shown when activeJourneys or AI memory is present, or in Demo Mode) */
      var liveJourneys = demoMode
        ? [
            { plate: 'ฉจ 8794', vehicleType: 'SUV', vehicleColor: 'ขาว', route: ['FD-OD-2-1', 'FD-OD-2-4', 'FD-OD-2-7'], matchScore: 93, visitCount: 5, state: 'exited' },
            { plate: 'กข 4521', vehicleType: 'เก๋ง', vehicleColor: 'เทา', route: ['FD-OD-1-1', 'FD-OD-1-4'], matchScore: 86, visitCount: 2, state: 'tracking' }
          ]
        : (ag && Array.isArray(ag.activeJourneys) ? ag.activeJourneys : []);
      var memCnt = demoMode ? 24 : Number((ag && ag.memoryCount) || 0);
      var reidName = demoMode ? 'MobileNetV3 · 0 โทเค้น' : ((ag && ag.reidBackend === 'mobilenetv3') ? 'MobileNetV3 · 0 โทเค้น' : (ag && ag.reidBackend ? 'OpenCV Re-ID · 0 โทเค้น' : ''));
      if (liveJourneys.length > 0 || memCnt > 0) {
        html += '<div class="scai-relay-bar">'
          + '<span style="font-weight:700;color:var(--accent);">🔗 ส่งต่อภาพข้ามกล้อง ' + CAMERAS.length + ' ตัว:</span>'
          + (memCnt > 0 ? ('<span class="scai-proof-pill info">🧠 ความจำรถสะสม ' + memCnt + ' คัน' + (reidName ? (' · ' + escapeHtml(reidName)) : '') + '</span>') : '')
          + liveJourneys.slice(0, 4).map(function (j) {
              var rTxt = (Array.isArray(j.route) && j.route.length) ? j.route.map(function (cid) {
                for (var ci = 0; ci < CAMERAS.length; ci++) { if (CAMERAS[ci].id === cid) return 'D' + CAMERAS[ci].ch; }
                return cid;
              }).join('→') : (j.lastCam || '');
              return '<span class="scai-relay-chip">🚗 ' + escapeHtml(j.plate || 'กำลังติดตาม')
                + (rTxt ? (' · ' + escapeHtml(rTxt)) : '')
                + (j.matchScore ? (' · ' + j.matchScore + '%') : '')
                + '</span>';
            }).join('')
          + '</div>';
      }
      html += '</section>';

      /* 1.5 Text-Only Realtime / 24-7 Study Mode, Person Re-ID Relay & Auto-Topology */
      var intelObj = (cameraNode && cameraNode.intelligence) || null;
      var pJourneys = (ag && Array.isArray(ag.personJourneys)) ? ag.personJourneys : [];
      var stStats = (ag && ag.studyStats) || null;
      var intelReps = (intelObj && Array.isArray(intelObj.reports)) ? intelObj.reports : [];
      var intelTopo = (intelObj && Array.isArray(intelObj.topology)) ? intelObj.topology : [];
      var intelSum = (intelObj && intelObj.summary) || { reportsCount: 0, learnedLinks: 0, baselineCells: 0 };
      if (pJourneys.length > 0 || intelReps.length > 0 || intelTopo.length > 0 || stStats || remoteMode === 'study' || remoteMode === 'live' || brainVaultState.lastSyncAt > 0 || isRemoteConsole) {
        html += '<section class="scai-panel" style="padding:12px 14px;">'
          + '<div style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px;margin-bottom:8px;">'
          + '<div style="display:flex;align-items:center;gap:7px;"><b style="font-size:13.5px;color:var(--text);">🧠 รายงานข้อความอัตโนมัติ · Person Re-ID &amp; ผังเชื่อมกล้อง</b>'
          + '<span class="scai-proof-pill info">ไม่บันทึกภาพลงดิสก์ในโหมดสด/เฝ้าเรียนรู้</span></div>'
          + '<div style="display:flex;flex-wrap:wrap;gap:6px;font-size:11px;color:var(--muted);">'
          + (stStats ? ('<span>⚡ ประหยัด CPU (Motion-Gate): <b>' + escapeHtml(stStats.motionSkipPct || 0) + '%</b></span>') : '')
          + '<span>🗺️ เส้นทางกล้องที่เรียนรู้: <b>' + (intelSum.learnedLinks || intelTopo.length || 0) + '</b></span>'
          + '<span>📊 Baseline โซน/ชั่วโมง: <b>' + (intelSum.baselineCells || 0) + '</b></span>'
          + '<span>📝 รายงานสะสม: <b>' + (intelSum.reportsCount || intelReps.length || 0) + '</b></span>'
          + '</div></div>'
          + '<div style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px;padding:7px 10px;margin-bottom:8px;border:1px solid var(--line);border-radius:8px;background:#f8fafc;font-size:11.5px;">'
          + '<div style="display:flex;flex-wrap:wrap;align-items:center;gap:8px;">'
          + '<b style="color:var(--text);">💾 คลังสมอง AI บนเครื่องคอนโทรล</b>'
          + '<span style="color:var(--muted);">ซิงก์อัตโนมัติทุก 10 นาที' + (brainVaultState.lastSyncAt ? (' · ล่าสุด ' + escapeHtml(formatTime(brainVaultState.lastSyncAt))) : '') + (brainVaultState.autoRestored ? ' · กู้คืนอัตโนมัติแล้ว' : '') + '</span>'
          + '<span style="color:var(--text);font-family:\'IBM Plex Mono\',monospace;font-size:10.5px;">รถ ' + brainVaultState.vehicles + ' · ผัง ' + brainVaultState.transitions + ' · Baseline ' + brainVaultState.baselines + '</span>'
          + (brainVaultState.error ? ('<span style="color:var(--danger);">(' + escapeHtml(brainVaultState.error) + ')</span>') : '')
          + '</div>'
          + '<div style="display:flex;flex-wrap:wrap;gap:5px;">'
          + '<button type="button" class="scai-btn" data-scai="brain-sync-now" style="min-height:26px;padding:0 9px;font-size:11px;" ' + (brainVaultState.syncing ? 'disabled' : '') + '>' + (brainVaultState.syncing ? '⏳ กำลังซิงก์...' : '🔄 ซิงก์ตอนนี้') + '</button>'
          + '<button type="button" class="scai-btn soft" data-scai="brain-restore" style="min-height:26px;padding:0 9px;font-size:11px;" ' + (brainVaultState.syncing ? 'disabled' : '') + '>📤 ส่งกลับเครื่องกล้อง</button>'
          + '<button type="button" class="scai-btn" data-scai="brain-download" style="min-height:26px;padding:0 9px;font-size:11px;">💾 ไฟล์ .json</button>'
          + '</div></div>';
        if (pJourneys.length > 0) {
          html += '<div style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:8px;">'
            + pJourneys.slice(0, 6).map(function (pj) {
              var rTxt = Array.isArray(pj.route) ? pj.route.join('→') : (pj.lastCam || '');
              return '<span class="scai-relay-chip">🚶 ' + escapeHtml(pj.outfit || 'บุคคล')
                + (pj.plate ? (' (รถ ' + escapeHtml(pj.plate) + ')') : '')
                + ' · ' + escapeHtml(rTxt) + '</span>';
            }).join('')
            + '</div>';
        }
        if (intelTopo.length > 0) {
          html += '<div style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:8px;">'
            + intelTopo.slice(0, 8).map(function (lk) {
              return '<span class="scai-proof-pill" style="background:#f8fafc;border-color:#e2e8f0;color:#334155;">🗺️ '
                + escapeHtml(lk.fromCam) + '→' + escapeHtml(lk.toCam) + ' ~' + escapeHtml(lk.avgSec) + 'วิ (x' + lk.count + ')</span>';
            }).join('')
            + '</div>';
        }
        if (intelReps.length > 0) {
          html += '<div style="max-height:140px;overflow-y:auto;border:1px solid var(--line);border-radius:8px;padding:6px 9px;background:#fafbfc;font-size:11.5px;display:flex;flex-direction:column;gap:4px;">'
            + intelReps.slice(0, 12).map(function (rp) {
              return '<div style="display:flex;gap:8px;align-items:baseline;">'
                + '<span style="color:var(--muted);font-family:\'IBM Plex Mono\',monospace;font-size:10.5px;flex-shrink:0;">' + escapeHtml(formatTime(rp.createdAt)) + '</span>'
                + '<span style="color:var(--text);">' + escapeHtml(rp.summary) + '</span></div>';
            }).join('')
            + '</div>';
        } else {
          html += '<div style="font-size:11.5px;color:var(--muted);">ยังไม่มีรายงานข้อความ — เลือกโหมด <b>🧠 เฝ้าเรียนรู้ 24 ชม.</b> หรือ <b>📡 ดูสด</b> เพื่อเริ่มเรียนรู้ผังเชื่อมกล้องและติดตามคนทั้งตึกแบบไม่เปลืองพื้นที่ดิสก์</div>';
        }
        html += '</section>';
      }

      /* 2. Dedicated Detail Monitor Screen + Case Nav + Detection Timeline */
      var selIdx = selectedEv ? visible.findIndex(function (x) { return x.id === selectedEv.id; }) : -1;
      html += '<section class="scai-panel scai-monitor-anchor">'
        + '<div class="scai-panel-head">'
        + '<div><b style="font-size:14.5px;color:var(--text);">📺 จอมอนิเตอร์ตรวจละเอียดเคส</b>'
        + '<span style="font-size:12px;color:var(--muted);margin-left:8px;">ภาพหลักฐานคู่ (ทะเบียน + คนลงจากรถ) พร้อมเส้นทางกล้องและเวลาที่พบ</span></div>'
        + (selectedEv
          ? ('<div class="scai-case-nav">'
            + (visible.length > 1
              ? ('<button type="button" class="scai-btn" data-scai="prev-ev" style="min-height:30px;padding:0 9px;" ' + (selIdx <= 0 ? 'disabled' : '') + '>◀</button>'
                + '<span style="font-size:11.5px;color:var(--muted);font-family:\'IBM Plex Mono\',monospace;padding:0 4px;">เคส ' + (selIdx + 1) + '/' + visible.length + '</span>'
                + '<button type="button" class="scai-btn" data-scai="next-ev" style="min-height:30px;padding:0 9px;" ' + (selIdx >= visible.length - 1 ? 'disabled' : '') + '>▶</button>')
              : '')
            + '<button type="button" class="scai-btn soft" data-scai="zoom-ev" data-id="' + escapeHtml(selectedEv.id) + '" style="min-height:30px;padding:0 11px;">🔍 ขยายเต็มจอ</button>'
            + '</div>')
          : '')
        + '</div>';

      if (selectedEv) {
        var isEdSel = editingId === selectedEv.id;
        var selTime = formatTime(selectedEv.capturedAt) + ' น.';
        var selDate = formatThaiDate(selectedEv.date);
        html += '<div class="scai-monitor-grid">'
          + '<div class="scai-monitor-box">'
          + '<div style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:6px;font-size:12px;color:var(--muted);">'
          + '<span><b style="color:var(--text);">🕒 เวลาที่ตรวจพบ: ' + escapeHtml(selTime) + '</b> · วันที่ ' + escapeHtml(selDate) + '</span>'
          + '<span>📍 <b style="color:var(--text);">' + escapeHtml(selectedEv.zone || 'ไม่ระบุโซน') + '</b></span>'
          + '</div>'
          + '<div class="scai-monitor-screens">'
          + '<div class="scai-screen" data-scai="zoom-ev" data-id="' + escapeHtml(selectedEv.id) + '">'
          + '<span class="scai-screen-tag">จอ ① ป้ายทะเบียน · ' + escapeHtml(camWithCh(selectedEv.entryCam)) + '</span>'
          + (selectedEv.carImg ? ('<img src="' + escapeHtml(selectedEv.carImg) + '" alt="ภาพรถและป้ายทะเบียน">') : '<div class="scai-screen-empty"><span style="font-size:22px;">🚗</span><span>ยังไม่มีภาพป้ายทะเบียน</span></div>')
          + '<div class="scai-screen-foot"><span class="scai-screen-pill">🕒 ' + escapeHtml(selTime) + '</span><span class="scai-screen-pill">คลิกเพื่อขยาย</span></div>'
          + '</div>'
          + '<div class="scai-screen" data-scai="zoom-ev" data-id="' + escapeHtml(selectedEv.id) + '">'
          + '<span class="scai-screen-tag person">จอ ② คนลงจากรถ · ' + escapeHtml(camWithCh(selectedEv.parkCam)) + '</span>'
          + (selectedEv.personImg ? ('<img src="' + escapeHtml(selectedEv.personImg) + '" alt="จังหวะคนลงจากรถ">') : '<div class="scai-screen-empty"><span style="font-size:22px;">🚶</span><span>รอจับจังหวะคนลงจากรถ</span></div>')
          + '<div class="scai-screen-foot"><span class="scai-screen-pill">📍 ' + escapeHtml(selectedEv.zone || 'จุดจอด') + '</span><span class="scai-screen-pill">คลิกเพื่อขยาย</span></div>'
          + '</div></div></div>'
          + '<div class="scai-inspect">'
          + '<div style="display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:8px;">'
          + '<span class="scai-plate-badge"><span>' + escapeHtml(selectedEv.plate || 'ไม่พบป้าย') + '</span>'
          + (selectedEv.province ? ('<span class="scai-plate-prov">' + escapeHtml(selectedEv.province) + '</span>') : '')
          + '</span>'
          + (selectedEv.plateConf ? ('<span class="scai-conf">ความแม่นยำ AI ' + selectedEv.plateConf + '%</span>') : '')
          + '</div>'
          + '<div class="scai-route-pill"><span>🛣️ ' + escapeHtml(formatRoutePath(selectedEv)) + '</span><span style="color:var(--muted);font-weight:500;">· ' + escapeHtml(selectedEv.zone || 'ไม่ระบุโซน') + '</span></div>'
          + ((selectedEv.exitProof || selectedEv.matchScore || selectedEv.visitCount || selectedEv.driverMatch || selectedEv.driverOutfit)
            ? ('<div class="scai-proof-row">'
              + (selectedEv.exitProof && String(selectedEv.exitProof).indexOf('spawn_at_door') === 0 ? '<span class="scai-proof-pill ok" title="ตรวจยืนยันว่าบุคคลปรากฏตัวจากบริเวณประตูรถหลังรถเข้าจอด ไม่ใช่คนเดินผ่าน">✓ ยืนยันลงจากประตูรถคันนี้</span>' : '')
              + (selectedEv.matchScore > 0 ? ('<span class="scai-proof-pill info" title="' + escapeHtml(selectedEv.matchReason || 'จับคู่ข้ามกล้องด้วย Visual Re-ID') + '">🔗 ส่งต่อข้ามกล้อง ' + selectedEv.matchScore + '%</span>') : '')
              + (selectedEv.visitCount > 0 ? ('<span class="scai-proof-pill">🧠 จำรถคันนี้ (ครั้งที่ ' + selectedEv.visitCount + ')</span>') : '')
              + (selectedEv.driverMatch ? ('<span class="scai-proof-pill ' + (String(selectedEv.driverMatch).indexOf('ต่างจากเดิม') >= 0 ? 'warn' : 'ok') + '">👤 ' + escapeHtml(selectedEv.driverMatch) + (selectedEv.driverOutfit ? (' · ' + escapeHtml(selectedEv.driverOutfit)) : '') + '</span>') : (selectedEv.driverOutfit ? ('<span class="scai-proof-pill">👕 ' + escapeHtml(selectedEv.driverOutfit) + '</span>') : ''))
              + '</div>')
            : '')
          + (selectedEv.vehicleType || selectedEv.vehicleColor ? ('<div style="font-size:12px;color:var(--muted);">🚗 ลักษณะรถ: <b style="color:var(--text);">' + escapeHtml([selectedEv.vehicleType, selectedEv.vehicleColor].filter(Boolean).join(' สี')) + '</b></div>') : '')
          + '<div class="scai-timeline">'
          + '<div class="scai-tl-item"><span class="scai-tl-dot"></span><span class="scai-tl-title">① จุดจับป้ายทะเบียน</span><span class="scai-tl-sub">กล้อง <b style="color:var(--text);">' + escapeHtml(camWithCh(selectedEv.entryCam)) + '</b> · เวลา <b style="color:var(--text);">' + escapeHtml(selTime) + '</b> (' + escapeHtml(selDate) + ')</span></div>'
          + '<div class="scai-tl-item"><span class="scai-tl-dot ok"></span><span class="scai-tl-title">② จุดจอดรถ &amp; จังหวะลงจากรถ</span><span class="scai-tl-sub">กล้อง <b style="color:var(--text);">' + escapeHtml(camWithCh(selectedEv.parkCam)) + '</b> · โซน <b style="color:var(--text);">' + escapeHtml(selectedEv.zone || '—') + '</b> · เวลา ' + escapeHtml(selTime) + '</span></div>'
          + '<div class="scai-tl-item"><span class="scai-tl-dot ' + ((selectedEv.isStaff || selectedEv.staffName) ? 'ok' : 'warn') + '"></span><span class="scai-tl-title">③ ผลเทียบรายชื่อเจ้าหน้าที่</span><span class="scai-tl-sub">'
          + ((selectedEv.isStaff || selectedEv.staffName) ? ('<b style="color:var(--ok);">✓ ' + escapeHtml(selectedEv.staffName || 'เจ้าหน้าที่') + (selectedEv.staffDept ? (' (' + escapeHtml(selectedEv.staffDept) + ')') : '') + '</b>') : '<b style="color:var(--warn);">⚠️ ยังไม่พบในรายชื่อเจ้าหน้าที่ (รอตรวจสอบ)</b>')
          + '</span></div></div>';

        if (selectedEv.note && !isEdSel) {
          html += '<div style="font-size:12px;color:var(--muted);background:var(--panel-2);border-left:3px solid var(--accent);padding:6px 10px;border-radius:0 8px 8px 0;">💬 ' + escapeHtml(selectedEv.note) + '</div>';
        }

        if (isEdSel) {
          html += '<div style="display:flex;flex-direction:column;gap:7px;padding:10px;border-radius:10px;border:1px solid var(--accent-line);background:var(--panel-2);">'
            + '<input type="text" data-scai="edit-plate" class="scai-input" value="' + escapeHtml(editDraft.plate) + '" placeholder="เลขทะเบียนรถ">'
            + '<input type="text" data-scai="edit-staff" class="scai-input" value="' + escapeHtml(editDraft.staffName) + '" placeholder="ชื่อเจ้าหน้าที่ (ถ้ามี)">'
            + '<input type="text" data-scai="edit-note" class="scai-input" value="' + escapeHtml(editDraft.note) + '" placeholder="หมายเหตุเพิ่มเติม…">'
            + '<div style="display:flex;gap:6px;justify-content:flex-end;">'
            + '<button type="button" class="scai-btn primary" data-scai="save-edit" data-id="' + escapeHtml(selectedEv.id) + '">บันทึก</button>'
            + '<button type="button" class="scai-btn" data-scai="cancel-edit">ยกเลิก</button>'
            + '</div></div>';
        } else {
          html += '<div style="display:flex;flex-wrap:wrap;gap:6px;padding-top:6px;border-top:1px solid var(--line);">'
            + '<button type="button" class="scai-btn ' + (selectedEv.status === 'verified' ? 'ok' : '') + '" data-scai="set-status" data-id="' + escapeHtml(selectedEv.id) + '" data-status="verified" style="min-height:31px;padding:0 10px;">✓ ยืนยันถูกต้อง</button>'
            + '<button type="button" class="scai-btn ' + (selectedEv.status === 'alert' ? 'warn' : '') + '" data-scai="set-status" data-id="' + escapeHtml(selectedEv.id) + '" data-status="alert" style="min-height:31px;padding:0 10px;">⚑ แจ้งตรวจ</button>'
            + '<button type="button" class="scai-btn" data-scai="open-edit" data-id="' + escapeHtml(selectedEv.id) + '" style="min-height:31px;padding:0 10px;">✎ แก้ไข</button>'
            + '<button type="button" class="scai-btn soft" data-scai="open-storyboard" data-id="' + escapeHtml(selectedEv.id) + '" style="min-height:31px;padding:0 10px;">📋 สรุปเส้นทาง</button>'
            + (!demoMode ? ('<button type="button" class="scai-btn warn" data-scai="mark-fp" data-id="' + escapeHtml(selectedEv.id) + '" style="min-height:31px;padding:0 10px;" title="ลบเคสนี้และจำจุดหลอกเพื่อสอน AI ไม่ให้จับซ้ำ">🚫 จับผิด (สอน AI)</button>') : '')
            + (isAdmin && !demoMode ? ('<button type="button" class="scai-btn danger" data-scai="del-ev" data-id="' + escapeHtml(selectedEv.id) + '" style="min-height:31px;padding:0 10px;margin-left:auto;">ลบ</button>') : '')
            + '</div>';
        }
        html += '</div></div>';
      } else {
        html += '<div class="scai-monitor-grid">'
          + '<div class="scai-monitor-box">'
          + '<div class="scai-monitor-screens">'
          + '<div class="scai-screen" style="cursor:default;"><div class="scai-screen-empty"><span style="font-size:26px;">🚗</span><b>จอ ① รอรับภาพป้ายทะเบียน</b><span>กล้อง D1 · D10 · D11 · D16 · D27 · D30 · D31</span></div></div>'
          + '<div class="scai-screen" style="cursor:default;"><div class="scai-screen-empty"><span style="font-size:26px;">🚶</span><b>จอ ② รอรับภาพจังหวะคนลงจากรถ</b><span>กล้องลานจอดโซน 1 · โซน 2 · โซน 5</span></div></div>'
          + '</div></div>'
          + '<div class="scai-inspect">'
          + '<b style="font-size:13.5px;color:var(--text);">พร้อมแสดงผลตรวจละเอียดทันทีที่เครื่องกล้องส่งภาพเข้า</b>'
          + '<div class="scai-timeline">'
          + '<div class="scai-tl-item"><span class="scai-tl-dot"></span><span class="scai-tl-title">1. เปิดแอป START_SOC_AI ที่เครื่องกล้อง</span><span class="scai-tl-sub">กดปุ่มทดสอบ 1 กล้อง หรือสแกนย้อนหลัง 06:00–08:00</span></div>'
          + '<div class="scai-tl-item"><span class="scai-tl-dot ok"></span><span class="scai-tl-title">2. ดูสถานะและภาพเด้งเข้าจอนี้สดๆ</span><span class="scai-tl-sub">ระบบรีเฟรชอัตโนมัติทุก ~1 วินาที ผ่าน Local Server พร้อมบอกจุดกล้องและเวลาเป๊ะ</span></div>'
          + '<div class="scai-tl-item"><span class="scai-tl-dot warn"></span><span class="scai-tl-title">3. ทดลองดูหน้าตาจอก่อนได้ทันที</span><span class="scai-tl-sub">กดปุ่มด้านล่างเพื่อพรีวิวตัวอย่างโดยไม่กระทบข้อมูลจริง</span></div>'
          + '</div>'
          + '<div style="display:flex;flex-wrap:wrap;gap:7px;">'
          + '<button type="button" class="scai-btn primary" data-scai="toggle-demo">🧪 ลองเปิดพรีวิวตัวอย่างหน้าจอ</button>'
          + '<button type="button" class="scai-btn" data-scai="import-local">📥 นำเข้าภาพ captures</button>'
          + '</div></div></div>';
      }
      html += '</section>';

      /* Dynamic Camera Visual Map */
      html += '<section class="scai-panel">'
        + '<div class="scai-panel-head">'
        + '<div><b style="font-size:14px;color:var(--text);">📡 ผังกล้องทั้ง ' + totalCamCount + ' ตัว · NVR6 (' + NVR_IP + ')</b>'
        + '<span style="font-size:12px;color:var(--muted);margin-left:8px;">คลิกชื่อกล้องเพื่อกรองดูเฉพาะภาพที่พบจากจุดนั้น</span></div>'
        + (activeCam ? ('<button type="button" class="scai-btn soft" data-scai="clear-cam" style="min-height:28px;padding:0 10px;font-size:11.5px;">✕ ล้างตัวกรองกล้อง (' + escapeHtml(camWithCh(activeCam)) + ')</button>') : '')
        + '</div>'
        + '<div class="scai-cam-groups">';

      var scanCamStr = ag && agOnline && ag.currentCam ? String(ag.currentCam) : '';
      var relayCamSet = {};
      liveJourneys.forEach(function (j) {
        (Array.isArray(j.route) ? j.route : []).forEach(function (cid) { relayCamSet[cid] = true; });
      });
      var selRouteSet = {};
      if (selectedEv) {
        if (selectedEv.entryCam) selRouteSet[selectedEv.entryCam] = true;
        if (selectedEv.parkCam) selRouteSet[selectedEv.parkCam] = true;
        (Array.isArray(selectedEv.routePath) ? selectedEv.routePath : []).forEach(function (cid) { selRouteSet[cid] = true; });
      }
      var roleGroups = [
        { key: 'plate',  title: '🎯 จุดจับป้ายทะเบียน (' + camByRole.plate.length + ' ตัว)',       list: camByRole.plate },
        { key: 'hybrid', title: '⚡ ผสม ป้าย + จุดจอด (' + camByRole.hybrid.length + ' ตัว)',       list: camByRole.hybrid },
        { key: 'park',   title: '🅿️ ลานจอด & คนลงจากรถ (' + camByRole.park.length + ' ตัว)',    list: camByRole.park }
      ];
      if (camByRole.person.length) {
        roleGroups.push({ key: 'person', title: '🚶 มุมบุคคล / ทางเดิน (' + camByRole.person.length + ' ตัว)', list: camByRole.person });
      }
      roleGroups.forEach(function (grp) {
        html += '<div class="scai-cam-group">'
          + '<div class="scai-cam-gtitle">' + grp.title + '</div>'
          + '<div class="scai-cam-chips">';
        grp.list.forEach(function (c) {
          var cnt = stats.byCam[c.id] || 0;
          var isAct = activeCam === c.id;
          var isSelCam = !!selRouteSet[c.id];
          var isRelay = !!relayCamSet[c.id];
          var isScan = !!(scanCamStr && scanCamStr.indexOf(c.id) >= 0);
          html += '<button type="button" class="scai-cam-chip ' + (isAct ? 'active' : '') + (isSelCam ? ' is-selected' : '') + (isRelay ? ' is-relay' : '') + (isScan ? ' is-scanning' : '') + '" data-scai="pick-cam" data-cam="' + escapeHtml(c.id) + '" title="ช่อง D' + c.ch + ' · ' + escapeHtml(c.zone) + ' · ' + escapeHtml(c.label) + (c.angleNote ? (' · ' + escapeHtml(c.angleNote)) : '') + (isRelay ? ' · กำลังส่งต่อรถข้ามกล้อง' : '') + '">'
            + '<span style="opacity:0.7;">D' + c.ch + '</span><span>' + escapeHtml(c.id) + '</span>'
            + (cnt ? ('<span class="scai-cam-cnt">' + cnt + '</span>') : '')
            + '</button>';
        });
        html += '</div></div>';
      });
      html += '</div></section>';

      /* 4. Filter Bar + Detailed Detection List Table (Click Row to Inspect on Monitor) */
      html += '<section class="scai-panel">'
        + '<div class="scai-panel-head">'
        + '<div style="font-weight:700;font-size:14px;color:var(--text);">📋 รายการตรวจจับละเอียด <span style="font-weight:400;color:var(--muted);font-size:12px;">(' + visible.length + ' รายการ · คลิกแถวเพื่อดูบนจอมอนิเตอร์ด้านบน)</span></div>'
        + '<div class="scai-toolbar">'
        + '<input type="text" data-scai="search-input" class="scai-input" value="' + escapeHtml(query) + '" placeholder="🔍 ค้นทะเบียน / ชื่อเจ้าหน้าที่ / กล้อง…" style="width:230px;">'
        + '<input type="date" data-scai="date-input" class="scai-input" value="' + escapeHtml(activeDate) + '" style="width:146px;">'
        + (activeDate ? '<button type="button" class="scai-btn" data-scai="clear-date" style="min-height:32px;padding:0 9px;">ทุกวัน</button>' : '')
        + '</div></div>'
        + '<div class="scai-tabs">'
        + [
            { id: 'all',      label: 'ทั้งหมด (' + stats.total + ')' },
            { id: 'staff',    label: '🪪 เจ้าหน้าที่ (' + stats.staff + ')' },
            { id: 'unknown',  label: '⚠️ รถนอก/รอตรวจ (' + stats.unknown + ')' },
            { id: 'dual',     label: '📸 ครบ 2 ช็อต (' + stats.dual + ')' },
            { id: 'verified', label: '✓ ยืนยันแล้ว (' + stats.verified + ')' },
            { id: 'alert',    label: '⚑ แจ้งตรวจ (' + stats.alert + ')' }
          ].map(function (t) {
            return '<button type="button" class="scai-tab ' + (activeTab === t.id ? 'active' : '') + '" data-scai="set-tab" data-tab="' + t.id + '">' + t.label + '</button>';
          }).join('')
        + '</div>';

      if (loading && !visible.length) {
        html += '<div class="scai-empty"><div style="font-size:22px;">📡</div><div>กำลังโหลดรายการตรวจจับจากระบบ…</div></div>';
      } else if (!visible.length) {
        html += '<div class="scai-empty">'
          + '<div style="font-size:26px;">📋</div>'
          + '<div style="font-size:13.5px;font-weight:700;color:var(--text);">ยังไม่มีรายการตรวจจับในตัวกรองนี้</div>'
          + '<div style="font-size:12px;color:var(--muted);">เมื่อ AI ตรวจพบรถและคนลงจากรถ ตารางนี้จะแสดงเวลา จุดกล้อง ทะเบียน และภาพย่อให้อัตโนมัติ</div>'
          + '</div>';
      } else {
        html += '<div class="scai-table-wrap"><table class="scai-table"><thead><tr>'
          + '<th>เวลา / วันที่</th>'
          + '<th>ทะเบียนรถ</th>'
          + '<th>จุดที่พบ (กล้อง → โซน)</th>'
          + '<th>ภาพ 2 ช็อต</th>'
          + '<th>เจ้าหน้าที่ / แผนก</th>'
          + '<th>สถานะ</th>'
          + '<th style="text-align:right;">ตรวจละเอียด</th>'
          + '</tr></thead><tbody>';
        visible.forEach(function (ev) {
          var isSelRow = selectedEv && selectedEv.id === ev.id;
          var stLabel = ev.status === 'verified' ? '✓ ยืนยันแล้ว' : ev.status === 'alert' ? '⚑ แจ้งตรวจ' : 'รอตรวจ';
          var stCls = ev.status === 'verified' ? 'staff' : ev.status === 'alert' ? 'alert' : 'unknown';
          html += '<tr class="' + (isSelRow ? 'is-active' : '') + '" data-scai="select-ev" data-id="' + escapeHtml(ev.id) + '">'
            + '<td style="white-space:nowrap;"><div style="font-weight:700;font-family:\'IBM Plex Mono\',monospace;color:var(--text);">' + escapeHtml(formatTime(ev.capturedAt)) + ' น.</div><div style="font-size:11px;color:var(--muted);">' + escapeHtml(formatThaiDate(ev.date)) + '</div></td>'
            + '<td><div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap;"><span class="scai-plate-badge sm"><span>' + escapeHtml(ev.plate || 'ไม่พบป้าย') + '</span>'
            + (ev.province ? ('<span class="scai-plate-prov">' + escapeHtml(ev.province) + '</span>') : '')
            + '</span>' + (ev.plateConf ? ('<span class="scai-conf">' + ev.plateConf + '%</span>') : '') + '</div></td>'
            + '<td><div style="font-weight:600;color:var(--text);">' + escapeHtml(camWithCh(ev.entryCam)) + (ev.parkCam && ev.parkCam !== ev.entryCam ? (' → ' + escapeHtml(camWithCh(ev.parkCam))) : '') + '</div>'
            + '<div style="font-size:11.5px;color:var(--muted);">📍 ' + escapeHtml(ev.zone || '—') + (ev.vehicleType || ev.vehicleColor ? (' · ' + escapeHtml([ev.vehicleType, ev.vehicleColor].filter(Boolean).join(' สี'))) : '') + '</div></td>'
            + '<td><div class="scai-thumbs">'
            + '<span class="scai-thumb" title="ภาพป้ายทะเบียน">' + (ev.carImg ? ('<img src="' + escapeHtml(ev.carImg) + '" alt="ป้าย" loading="lazy">') : '🚗') + '</span>'
            + '<span class="scai-thumb" title="ภาพคนลงจากรถ">' + (ev.personImg ? ('<img src="' + escapeHtml(ev.personImg) + '" alt="คน" loading="lazy">') : '🚶') + '</span>'
            + '</div></td>'
            + '<td>' + ((ev.isStaff || ev.staffName) ? ('<div style="font-weight:600;color:var(--ok);">🪪 ' + escapeHtml(ev.staffName || 'เจ้าหน้าที่') + '</div>' + (ev.staffDept ? ('<div style="font-size:11px;color:var(--muted);">' + escapeHtml(ev.staffDept) + '</div>') : '')) : '<span style="color:var(--warn);font-weight:600;">⚠️ รถนอก / รอตรวจ</span>') + '</td>'
            + '<td><span class="scai-status ' + stCls + '">' + stLabel + '</span></td>'
            + '<td style="text-align:right;white-space:nowrap;"><button type="button" class="scai-btn ' + (isSelRow ? 'primary' : 'soft') + '" data-scai="select-ev-btn" data-id="' + escapeHtml(ev.id) + '" style="min-height:29px;padding:0 10px;font-size:11.5px;">' + (isSelRow ? '📺 กำลังดู' : '📺 ดูจอนี้') + '</button></td>'
            + '</tr>';
        });
        html += '</tbody></table></div>';
      }
      html += '</section>';

      /* Fullscreen Dual-Photo Lightbox Modal (Clean White Theme) */
      var activeLiveForModal = demoMode ? demoLf : liveFrame;
      if (liveLightbox && activeLiveForModal && activeLiveForModal.img) {
        html += '<div class="scai-modal-bg" data-scai="close-modal">'
          + '<div class="scai-modal" data-scai="modal-box">'
          + '<div class="scai-panel-head">'
          + '<div style="display:flex;flex-wrap:wrap;align-items:center;gap:10px;">'
          + '<b style="font-size:14.5px;color:var(--accent);">📡 ภาพสดจากกล้อง NVR6 · ' + escapeHtml(activeLiveForModal.cam || '') + '</b>'
          + '<span style="font-size:12.5px;color:var(--muted);">🕒 ' + escapeHtml(activeLiveForModal.clipTime ? ('คลิป ' + activeLiveForModal.clipTime + ' น.') : (formatTime(activeLiveForModal.capturedAt) + ' น.')) + ' · 🚗 รถ ' + (activeLiveForModal.cars || 0) + ' คัน · 🚶 คน ' + (activeLiveForModal.persons || 0) + ' คน</span>'
          + '</div>'
          + '<button type="button" class="scai-btn" data-scai="close-modal">✕ ปิด</button>'
          + '</div>'
          + '<img src="' + escapeHtml(activeLiveForModal.img) + '" style="width:100%;max-height:76vh;object-fit:contain;border-radius:12px;border:1px solid var(--line-2);background:#0f172a;">'
          + '</div></div>';
      } else if (lightboxEv) {
        html += '<div class="scai-modal-bg" data-scai="close-modal">'
          + '<div class="scai-modal" data-scai="modal-box">'
          + '<div class="scai-panel-head">'
          + '<div style="display:flex;flex-wrap:wrap;align-items:center;gap:10px;">'
          + '<span class="scai-plate-badge">' + escapeHtml(lightboxEv.plate || 'ไม่พบป้าย') + (lightboxEv.province ? ('<span class="scai-plate-prov">' + escapeHtml(lightboxEv.province) + '</span>') : '') + '</span>'
          + '<span style="font-size:13px;color:var(--muted);">🕒 <b style="color:var(--text);">' + escapeHtml(formatTime(lightboxEv.capturedAt)) + ' น.</b> · ' + escapeHtml(formatThaiDate(lightboxEv.date)) + ' · ' + escapeHtml(lightboxEv.zone || '') + ' · ' + escapeHtml(lightboxEv.staffName || 'ยังไม่ระบุชื่อเจ้าหน้าที่') + '</span>'
          + '</div>'
          + '<button type="button" class="scai-btn" data-scai="close-modal">✕ ปิด</button>'
          + '</div>'
          + '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:12px;">'
          + '<div style="display:flex;flex-direction:column;gap:6px;"><b style="color:var(--accent);font-size:12.5px;">① ภาพรถ &amp; ป้ายทะเบียน (' + escapeHtml(camWithCh(lightboxEv.entryCam)) + ')</b>'
          + (lightboxEv.carImg ? ('<img src="' + escapeHtml(lightboxEv.carImg) + '" style="width:100%;border-radius:12px;border:1px solid var(--line-2);">') : '<div class="scai-empty">ไม่มีภาพ</div>')
          + '</div>'
          + '<div style="display:flex;flex-direction:column;gap:6px;"><b style="color:var(--ok);font-size:12.5px;">② จุดจอด &amp; จังหวะคนลงจากรถ (' + escapeHtml(camWithCh(lightboxEv.parkCam)) + ')</b>'
          + (lightboxEv.personImg ? ('<img src="' + escapeHtml(lightboxEv.personImg) + '" style="width:100%;border-radius:12px;border:1px solid var(--line-2);">') : '<div class="scai-empty">ไม่มีภาพ</div>')
          + '</div></div>'
          + (lightboxEv.note ? ('<div style="font-size:12.5px;color:var(--muted);background:var(--panel-2);padding:8px 12px;border-radius:9px;">💬 ' + escapeHtml(lightboxEv.note) + '</div>') : '')
          + '<div style="display:flex;gap:8px;justify-content:flex-end;">'
          + '<button type="button" class="scai-btn soft" data-scai="open-storyboard" data-id="' + escapeHtml(lightboxEv.id) + '">📋 สรุปเส้นทาง</button>'
          + '</div>'
          + '</div></div>';
      } else if (storyboardEv) {
        var sbNorm = normalizePlate(storyboardEv.plate || '');
        var sbItems = enriched.filter(function (x) {
          if (sbNorm) return normalizePlate(x.plate || '') === sbNorm;
          return x.id === storyboardEv.id;
        }).slice().sort(function (a, b) { return (a.capturedAt || 0) - (b.capturedAt || 0); });
        if (!sbItems.length) sbItems = [storyboardEv];
        html += '<div class="scai-modal-bg" data-scai="close-modal">'
          + '<div class="scai-modal" data-scai="modal-box">'
          + '<div class="scai-panel-head">'
          + '<div style="display:flex;flex-wrap:wrap;align-items:center;gap:10px;">'
          + '<b style="font-size:15px;color:var(--accent);">📋 สรุปเส้นทางเหตุการณ์</b>'
          + '<span class="scai-plate-badge">' + escapeHtml(storyboardEv.plate || 'ไม่พบป้าย') + '</span>'
          + '<span style="font-size:12.5px;color:var(--muted);">ทั้งหมด ' + sbItems.length + ' ช็อต</span>'
          + '</div>'
          + '<div style="display:flex;gap:6px;">'
          + '<button type="button" class="scai-btn primary" data-scai="print-storyboard">🖨️ พิมพ์ / บันทึก PDF</button>'
          + '<button type="button" class="scai-btn" data-scai="close-modal">✕ ปิด</button>'
          + '</div></div>'
          + '<div style="display:flex;flex-direction:column;gap:12px;">'
          + sbItems.map(function (it, idx) {
            return '<div style="border:1px solid var(--line);border-radius:12px;padding:10px;background:#fafbfc;display:flex;flex-direction:column;gap:8px;">'
              + '<div style="font-size:12.5px;"><b>#' + (idx + 1) + ' · ' + escapeHtml(formatTime(it.capturedAt)) + ' น.</b> · ' + escapeHtml(formatThaiDate(it.date)) + ' · ' + escapeHtml(formatRoutePath(it)) + '</div>'
              + '<div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(240px,1fr));gap:8px;">'
              + (it.carImg ? ('<img src="' + escapeHtml(it.carImg) + '" style="width:100%;border-radius:8px;border:1px solid var(--line-2);">') : '')
              + (it.personImg ? ('<img src="' + escapeHtml(it.personImg) + '" style="width:100%;border-radius:8px;border:1px solid var(--line-2);">') : '')
              + '</div></div>';
          }).join('')
          + '</div></div></div>';
      } else if (roiModalOpen) {
        var roiCamsList = (Array.isArray(CAMERAS) && CAMERAS.length) ? CAMERAS : [];
        if (!roiCamId && roiCamsList.length) roiCamId = roiCamsList[0].id;
        var curZone = cameraZones[roiCamId] || { include: [], exclude: [] };
        var curFpCount = fpZones.filter(function (z) { return z.camId === roiCamId; }).length;
        html += '<div class="scai-modal-bg" data-scai="close-modal">'
          + '<div class="scai-modal" data-scai="modal-box">'
          + '<div class="scai-panel-head">'
          + '<b style="font-size:15px;color:var(--accent);">📐 วาดโซน ROI (ห้ามจับ / เฉพาะพื้นที่ใน รพ.)</b>'
          + '<button type="button" class="scai-btn" data-scai="close-modal">✕ ปิด</button>'
          + '</div>'
          + '<div style="display:flex;flex-wrap:wrap;gap:8px;align-items:center;">'
          + '<select class="scai-input" data-scai="roi-cam-select" style="width:auto;min-width:190px;">'
          + roiCamsList.map(function (c) {
            return '<option value="' + escapeHtml(c.id) + '"' + (c.id === roiCamId ? ' selected' : '') + '>' + escapeHtml(c.id + ' (D' + (c.ch || '') + ')') + '</option>';
          }).join('')
          + '</select>'
          + '<button type="button" class="scai-btn soft" data-scai="roi-snap"' + (demoMode ? ' disabled' : '') + '>📸 ดึงภาพกล้องนี้</button>'
          + '<button type="button" class="scai-btn ' + (roiDrawMode === 'exclude' ? 'danger' : '') + '" data-scai="roi-mode" data-mode="exclude">🚫 วาดโซนห้ามจับ (แดง)</button>'
          + '<button type="button" class="scai-btn ' + (roiDrawMode === 'include' ? 'ok' : '') + '" data-scai="roi-mode" data-mode="include">✅ วาดโซนจับเฉพาะ (เขียว)</button>'
          + '<button type="button" class="scai-btn" data-scai="roi-close-poly"' + (roiDraftPts.length < 3 ? ' disabled' : '') + '>✓ ปิดกรอบ (' + roiDraftPts.length + ' จุด)</button>'
          + '<button type="button" class="scai-btn" data-scai="roi-clear">🗑️ ล้างโซน</button>'
          + '<button type="button" class="scai-btn primary" data-scai="roi-save">💾 บันทึกโซน</button>'
          + '</div>'
          + '<div style="font-size:11.5px;color:var(--muted);">คลิกบนภาพเพื่อปักจุดรอบกรอบ (≥3 จุด) แล้วกด <b>✓ ปิดกรอบ</b> และ <b>💾 บันทึกโซน</b> · ปัจจุบัน: ห้ามจับ ' + (curZone.exclude || []).length + ' กรอบ · จับเฉพาะ ' + (curZone.include || []).length + ' กรอบ · จุดหลอกที่สอน AI ' + curFpCount + ' จุด</div>'
          + '<canvas data-scai="roi-canvas" width="640" height="360" style="width:100%;max-width:760px;height:auto;border-radius:10px;border:1px solid var(--line-2);background:#0f172a;cursor:crosshair;align-self:center;"></canvas>'
          + '</div></div>';
      }

      html += '</div>';
      if (prevHeight > 0) container.style.minHeight = prevHeight + 'px';
      container.innerHTML = html;
      container.style.minHeight = '';
      container.appendChild(hiddenImport);
      container.appendChild(hiddenUpdateZip);

      /* Wire DOM Events */
      function findEv(id) {
        return visible.filter(function (x) { return x.id === id; })[0] || enriched.filter(function (x) { return x.id === id; })[0];
      }

      async function patchEvent(ev, patch) {
        if (!ev) return;
        if (demoMode || ev.source === 'local-import') {
          if (demoMode) { onFlash('โหมดพรีวิวตัวอย่างไม่บันทึกลงระบบจริง'); return; }
          events = events.map(function (x) { return x.id === ev.id ? Object.assign({}, x, patch) : x; });
          render();
          return;
        }
        try {
          var res = await callApi({ action: 'update', id: ev.id, date: ev.date, patch: patch });
          if (res && res.event) {
            events = events.map(function (x) { return x.id === ev.id ? res.event : x; });
            render();
            onFlash('✓ อัปเดตรายการตรวจจับแล้ว');
          }
        } catch (err) {
          onFlash('อัปเดตไม่สำเร็จ: ' + (err && err.message ? err.message : 'error'));
        }
      }

      Array.prototype.forEach.call(container.querySelectorAll('[data-scai="toggle-demo"]'), function (b) {
        b.addEventListener('click', function () { demoMode = !demoMode; editingId = ''; render(); });
      });
      Array.prototype.forEach.call(container.querySelectorAll('[data-scai="import-local"]'), function (b) {
        b.addEventListener('click', function () { hiddenImport.click(); });
      });
      Array.prototype.forEach.call(container.querySelectorAll('[data-scai="toggle-staff"]'), function (b) {
        b.addEventListener('click', function () { showStaffDrawer = !showStaffDrawer; showAgentDrawer = false; render(); });
      });
      Array.prototype.forEach.call(container.querySelectorAll('[data-scai="quick-update"]'), function (b) {
        b.addEventListener('click', function () {
          var availUpd = (updateInfo && updateInfo.hasUpdate) ? updateInfo
            : (cameraNode && cameraNode.latestUpdate && cameraNode.latestUpdate.hasUpdate ? cameraNode.latestUpdate : null);
          if (availUpd && settingsDraft.updateManifestUrl) {
            updateInfo = availUpd;
            applyRemoteUpdate();
          } else if (settingsDraft.updateManifestUrl) {
            checkRemoteUpdate();
          } else {
            hiddenUpdateZip.click();
          }
        });
      });
      Array.prototype.forEach.call(container.querySelectorAll('[data-scai="toggle-agent"]'), function (b) {
        b.addEventListener('click', function () {
          showAgentDrawer = !showAgentDrawer;
          showStaffDrawer = false;
          if (showAgentDrawer) loadSettingsFromServer(false);
          else render();
        });
      });
      var cfgIp = container.querySelector('[data-scai="cfg-nvr-ip"]');
      if (cfgIp) cfgIp.addEventListener('input', function () { settingsDraft.nvrIp = cfgIp.value; });
      var cfgPort = container.querySelector('[data-scai="cfg-rtsp-port"]');
      if (cfgPort) cfgPort.addEventListener('input', function () { settingsDraft.rtspPort = cfgPort.value; });
      var cfgUser = container.querySelector('[data-scai="cfg-nvr-user"]');
      if (cfgUser) cfgUser.addEventListener('input', function () { settingsDraft.nvrUser = cfgUser.value; });
      var cfgPass = container.querySelector('[data-scai="cfg-nvr-pass"]');
      if (cfgPass) cfgPass.addEventListener('input', function () { settingsDraft.nvrPass = cfgPass.value; });
      var cfgRet = container.querySelector('[data-scai="cfg-retention"]');
      if (cfgRet) cfgRet.addEventListener('input', function () { settingsDraft.retentionDays = cfgRet.value; });
      var cfgPrev = container.querySelector('[data-scai="cfg-preview-int"]');
      if (cfgPrev) cfgPrev.addEventListener('input', function () { settingsDraft.previewIntervalSec = cfgPrev.value; });
      var cfgTz = container.querySelector('[data-scai="cfg-tz-shift"]');
      if (cfgTz) cfgTz.addEventListener('input', function () { settingsDraft.playbackTzShiftHours = cfgTz.value; });
      var cfgPin = container.querySelector('[data-scai="cfg-pin"]');
      if (cfgPin) cfgPin.addEventListener('input', function () { settingsDraft.pin = cfgPin.value; });
      var cfgClearPin = container.querySelector('[data-scai="cfg-clear-pin"]');
      if (cfgClearPin) cfgClearPin.addEventListener('change', function () { settingsDraft.clearPin = !!cfgClearPin.checked; });
      var cfgIncOnly = container.querySelector('[data-scai="cfg-incoming-only"]');
      if (cfgIncOnly) cfgIncOnly.addEventListener('change', function () { settingsDraft.incomingOnly = !!cfgIncOnly.checked; });
      var cfgSaveBtn = container.querySelector('[data-scai="cfg-save"]');
      if (cfgSaveBtn) cfgSaveBtn.addEventListener('click', function () { saveSettingsToServer(); });
      var cfgCleanupBtn = container.querySelector('[data-scai="cfg-cleanup"]');
      if (cfgCleanupBtn) cfgCleanupBtn.addEventListener('click', async function () {
        try {
          var res = await fetchJson('/api/settings', { method: 'POST', body: JSON.stringify({ action: 'cleanup' }) });
          var cl = (res && res.cleanup) || {};
          onFlash('✓ ล้างไฟล์เก่ากว่าเกณฑ์แล้ว: ลบ ' + (cl.deletedEvents || 0) + ' เคส, ' + (cl.deletedDirs || 0) + ' โฟลเดอร์');
          loadSettingsFromServer(false);
          if (!demoMode) loadEvents(true);
        } catch (err) {
          onFlash('ล้างไฟล์เก่าไม่สำเร็จ: ' + (err && err.message ? err.message : 'error'));
        }
      });
      var cfgInstallBtn = container.querySelector('[data-scai="cfg-install-ai"]');
      if (cfgInstallBtn) cfgInstallBtn.addEventListener('click', async function () {
        try {
          var res = await fetchJson('/api/settings', { method: 'POST', body: JSON.stringify({ action: 'install_ai' }) });
          onFlash('📦 ' + ((res && res.message) || 'เริ่มตรวจสอบ/ติดตั้งไลบรารี AI แล้ว'));
        } catch (err) {
          onFlash('สั่งติดตั้งไม่สำเร็จ: ' + (err && err.message ? err.message : 'error'));
        }
      });
      var cfgUploadZipBtn = container.querySelector('[data-scai="cfg-upload-zip"]');
      if (cfgUploadZipBtn) cfgUploadZipBtn.addEventListener('click', function () { hiddenUpdateZip.click(); });
      var cfgUpdateUrl = container.querySelector('[data-scai="cfg-update-url"]');
      if (cfgUpdateUrl) cfgUpdateUrl.addEventListener('input', function () { settingsDraft.updateManifestUrl = cfgUpdateUrl.value; });
      var cfgCheckUpdateBtn = container.querySelector('[data-scai="cfg-check-update"]');
      if (cfgCheckUpdateBtn) cfgCheckUpdateBtn.addEventListener('click', function () { checkRemoteUpdate(); });
      var cfgApplyUpdateBtn = container.querySelector('[data-scai="cfg-apply-update"]');
      if (cfgApplyUpdateBtn) cfgApplyUpdateBtn.addEventListener('click', function () { applyRemoteUpdate(); });
      var cfgStartTun = container.querySelector('[data-scai="cfg-start-tunnel"]');
      if (cfgStartTun) cfgStartTun.addEventListener('click', function () { toggleOnlineTunnel(true); });
      var cfgStopTun = container.querySelector('[data-scai="cfg-stop-tunnel"]');
      if (cfgStopTun) cfgStopTun.addEventListener('click', function () { toggleOnlineTunnel(false); });
      var cfgCopyTun = container.querySelector('[data-scai="cfg-copy-tunnel"]');
      if (cfgCopyTun) cfgCopyTun.addEventListener('click', function () {
        var t = settingsMeta && settingsMeta.tunnel;
        if (!t || !t.publicUrl) return;
        var clip = t.generatedPin ? (t.publicUrl + ' (PIN: ' + t.generatedPin + ')') : t.publicUrl;
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(clip).then(function () { onFlash('✓ คัดลอกลิงก์ออนไลน์แล้ว: ' + clip); }).catch(function () { onFlash(clip); });
        } else {
          onFlash(clip);
        }
      });
      var cfgTunTok = container.querySelector('[data-scai="cfg-tunnel-token"]');
      if (cfgTunTok) cfgTunTok.addEventListener('input', function () { settingsDraft.tunnelToken = cfgTunTok.value; });
      var cfgTunUrl = container.querySelector('[data-scai="cfg-tunnel-url"]');
      if (cfgTunUrl) cfgTunUrl.addEventListener('input', function () { settingsDraft.tunnelCustomUrl = cfgTunUrl.value; });
      var cfgClearTunTok = container.querySelector('[data-scai="cfg-clear-tunnel-token"]');
      if (cfgClearTunTok) cfgClearTunTok.addEventListener('change', function () { settingsDraft.clearTunnelToken = !!cfgClearTunTok.checked; });
      var cfgBrainSrc = container.querySelector('[data-scai="cfg-brain-source-url"]');
      if (cfgBrainSrc) cfgBrainSrc.addEventListener('input', function () { settingsDraft.brainSyncSourceUrl = cfgBrainSrc.value; });
      var cfgBrainInt = container.querySelector('[data-scai="cfg-brain-interval-min"]');
      if (cfgBrainInt) cfgBrainInt.addEventListener('input', function () { settingsDraft.brainSyncIntervalMin = Number(cfgBrainInt.value) || 10; });
      var brainSyncBtn = container.querySelector('[data-scai="brain-sync-now"]');
      if (brainSyncBtn) brainSyncBtn.addEventListener('click', function () { syncBrainToControlVault(true); });
      var brainRestoreBtn = container.querySelector('[data-scai="brain-restore"]');
      if (brainRestoreBtn) brainRestoreBtn.addEventListener('click', function () { restoreBrainToCamera(); });
      var brainDlBtn = container.querySelector('[data-scai="brain-download"]');
      if (brainDlBtn) brainDlBtn.addEventListener('click', function () { downloadBrainJson(); });

      var exportBtn = container.querySelector('[data-scai="export-excel"]');
      if (exportBtn) exportBtn.addEventListener('click', function () { exportExcel(visible, 'xlsx'); });
      var clearJobBtn = container.querySelector('[data-scai="clear-job-date"]');
      if (clearJobBtn) clearJobBtn.addEventListener('click', function () {
        if (demoMode || !activeDate) return;
        if (!window.confirm('ยืนยันลบภาพและเคสตรวจจับทั้งหมดของวันที่ ' + activeDate + '?\n(กดยกเลิกถ้ายังไม่ได้เซฟ/ส่งออกรายงาน Excel หรือ CSV)')) return;
        clearJobBtn.disabled = true;
        var hdrs = { 'Content-Type': 'application/json', 'X-SOC-Client': isRemoteConsole ? 'remote' : 'local' };
        var tok = getToken();
        if (tok) hdrs.Authorization = 'Bearer ' + tok;
        fetch('/api/jobs/clear', {
          method: 'POST',
          headers: hdrs,
          body: JSON.stringify({ date: activeDate })
        }).then(function (r) { return r.json(); }).then(function (res) {
          if (res && res.ok) {
            onFlash('🗑️ ลบงานวันที่ ' + res.date + ' แล้ว (' + res.deletedEvents + ' เคส, ' + res.deletedImages + ' ภาพ)');
            loadEvents();
          } else {
            onFlash((res && res.error) || 'ลบงานไม่สำเร็จ');
            render();
          }
        }).catch(function () {
          onFlash('ลบงานไม่สำเร็จ');
          render();
        });
      });
      var exportCsvBtn = container.querySelector('[data-scai="export-csv"]');
      if (exportCsvBtn) exportCsvBtn.addEventListener('click', function () { exportExcel(visible, 'csv'); });
      var refreshBtn = container.querySelector('[data-scai="refresh"]');
      if (refreshBtn) refreshBtn.addEventListener('click', function () { demoMode = false; loadEvents(false); });

      var staffTa = container.querySelector('[data-scai="staff-textarea"]');
      if (staffTa) staffTa.addEventListener('input', function () {
        staffText = staffTa.value;
        try { localStorage.setItem(STAFF_STORAGE_KEY, staffText); } catch (_) {}
        clearTimeout(staffSaveTimer);
        staffSaveTimer = setTimeout(function () {
          fetchJson('/api/staff', { method: 'POST', body: JSON.stringify({ staffText: staffText }) }).catch(function () {});
        }, 500);
      });

      Array.prototype.forEach.call(container.querySelectorAll('[data-scai="pick-cam"]'), function (b) {
        b.addEventListener('click', function () {
          var id = b.getAttribute('data-cam') || '';
          activeCam = activeCam === id ? '' : id;
          render();
        });
      });
      var clearCamBtn = container.querySelector('[data-scai="clear-cam"]');
      if (clearCamBtn) clearCamBtn.addEventListener('click', function () { activeCam = ''; render(); });

      var searchIn = container.querySelector('[data-scai="search-input"]');
      if (searchIn) searchIn.addEventListener('input', function () { query = searchIn.value; render(); });
      var dateIn = container.querySelector('[data-scai="date-input"]');
      if (dateIn) dateIn.addEventListener('change', function () { activeDate = dateIn.value; if (!demoMode) loadEvents(false); else render(); });
      var clearDateBtn = container.querySelector('[data-scai="clear-date"]');
      if (clearDateBtn) clearDateBtn.addEventListener('click', function () { activeDate = ''; if (!demoMode) loadEvents(false); else render(); });

      Array.prototype.forEach.call(container.querySelectorAll('[data-scai="set-tab"]'), function (b) {
        b.addEventListener('click', function () { activeTab = b.getAttribute('data-tab') || 'all'; render(); });
      });
      Array.prototype.forEach.call(container.querySelectorAll('[data-scai="kpi-tab"]'), function (b) {
        b.addEventListener('click', function () {
          var t = b.getAttribute('data-tab') || 'all';
          activeTab = t;
          if (t === 'all') activeCam = '';
          render();
        });
      });
      var prevEvBtn = container.querySelector('[data-scai="prev-ev"]');
      if (prevEvBtn) prevEvBtn.addEventListener('click', function () {
        if (selIdx > 0 && visible[selIdx - 1]) { selectedId = visible[selIdx - 1].id; editingId = ''; render(); }
      });
      var nextEvBtn = container.querySelector('[data-scai="next-ev"]');
      if (nextEvBtn) nextEvBtn.addEventListener('click', function () {
        if (selIdx >= 0 && selIdx < visible.length - 1 && visible[selIdx + 1]) { selectedId = visible[selIdx + 1].id; editingId = ''; render(); }
      });

      function selectEventRow(id) {
        if (!id) return;
        selectedId = id;
        editingId = '';
        render();
        var mon = container.querySelector('.scai-monitor-anchor');
        if (mon && mon.scrollIntoView) {
          try { mon.scrollIntoView({ behavior: 'smooth', block: 'nearest' }); } catch (_) {}
        }
      }
      Array.prototype.forEach.call(container.querySelectorAll('[data-scai="select-ev"]'), function (row) {
        row.addEventListener('click', function () { selectEventRow(row.getAttribute('data-id')); });
      });
      Array.prototype.forEach.call(container.querySelectorAll('[data-scai="select-ev-btn"]'), function (btn) {
        btn.addEventListener('click', function (e) { e.stopPropagation(); selectEventRow(btn.getAttribute('data-id')); });
      });

      Array.prototype.forEach.call(container.querySelectorAll('[data-scai="remote-mode"]'), function (b) {
        b.addEventListener('click', function () { remoteMode = b.getAttribute('data-mode') || 'playback'; render(); });
      });
      Array.prototype.forEach.call(container.querySelectorAll('[data-scai="remote-speed"]'), function (b) {
        b.addEventListener('click', function () {
          var sp = b.getAttribute('data-speed') || 'auto';
          remoteSpeedMode = sp;
          if (agRunning || demoMode) {
            sendLiveControl({ speedMode: sp }, sp === 'auto' ? '🤖 เปิดโหมด AI คุมสปีดอัตโนมัติ' : ('⚡ ปรับสปีดกรอเป็น x' + sp));
          } else {
            render();
          }
        });
      });
      Array.prototype.forEach.call(container.querySelectorAll('[data-scai="monitor-view"]'), function (b) {
        b.addEventListener('click', function () { monitorView = b.getAttribute('data-view') || 'single'; render(); });
      });
      Array.prototype.forEach.call(container.querySelectorAll('[data-scai="wall-focus"]'), function (card) {
        card.addEventListener('click', function () {
          var cid = card.getAttribute('data-cam') || '';
          if (!cid) return;
          activeCam = cid;
          var cf = (demoMode ? demoCamMap : camFrames)[cid];
          if (cf && cf.seq) scrubSeq = cf.seq;
          monitorView = 'single';
          render();
        });
      });
      Array.prototype.forEach.call(container.querySelectorAll('[data-scai="ctrl-seek"]'), function (b) {
        b.addEventListener('click', function () {
          var delta = parseInt(b.getAttribute('data-delta') || '0', 10);
          if (!delta) return;
          if (demoMode && effTimeline.length) {
            var nextI = Math.max(0, Math.min(effTimeline.length - 1, scrubIdx + (delta < 0 ? -1 : 1)));
            scrubSeq = effTimeline[nextI].seq;
            onFlash((delta < 0 ? '⏪ ย้อนกลับ ' : '⏩ ข้ามไปหน้า ') + Math.abs(delta) + ' วิ (พรีวิว)');
            render();
            return;
          }
          scrubSeq = null;
          sendLiveControl({ seekDeltaSec: delta }, (delta < 0 ? '⏪ สั่งย้อนกลับ ' : '⏩ สั่งข้ามไปหน้า ') + Math.abs(delta) + ' วิ');
        });
      });
      var pauseBtn = container.querySelector('[data-scai="ctrl-pause"]');
      if (pauseBtn) pauseBtn.addEventListener('click', function () {
        var nextP = !(runtimeControl && runtimeControl.paused);
        sendLiveControl({ paused: nextP }, nextP ? '⏸ พักการสแกนชั่วคราว' : '▶ เล่นต่อแล้ว');
      });
      var scrubRange = container.querySelector('[data-scai="scrub-range"]');
      if (scrubRange) scrubRange.addEventListener('input', function () {
        var idx = parseInt(scrubRange.value || '0', 10);
        if (effTimeline[idx]) {
          scrubSeq = (idx === effTimeline.length - 1 && !demoMode) ? null : effTimeline[idx].seq;
          render();
        }
      });
      var scrubLiveBtn = container.querySelector('[data-scai="scrub-live"]');
      if (scrubLiveBtn) scrubLiveBtn.addEventListener('click', function () { scrubSeq = null; render(); });
      var toggleAuditBtn = container.querySelector('[data-scai="toggle-audit"]');
      if (toggleAuditBtn) toggleAuditBtn.addEventListener('click', function () { showAuditLog = !showAuditLog; render(); });
      var nodeCopyUrlBtn = container.querySelector('[data-scai="node-copy-url"]');
      if (nodeCopyUrlBtn) nodeCopyUrlBtn.addEventListener('click', function () {
        var u = cameraNode && cameraNode.tunnelUrl;
        if (!u) return;
        if (navigator.clipboard && navigator.clipboard.writeText) {
          navigator.clipboard.writeText(u).then(function () { onFlash('✓ คัดลอกลิงก์ออนไลน์แล้ว: ' + u); }).catch(function () { onFlash(u); });
        } else {
          onFlash(u);
        }
      });
      Array.prototype.forEach.call(container.querySelectorAll('[data-scai="audit-jump"]'), function (b) {
        b.addEventListener('click', function () {
          var seq = parseInt(b.getAttribute('data-seq') || '0', 10);
          if (!seq) return;
          scrubSeq = seq;
          monitorView = 'single';
          render();
        });
      });
      Array.prototype.forEach.call(container.querySelectorAll('[data-scai="remote-mission"]'), function (b) {
        b.addEventListener('click', function () { remoteMission = b.getAttribute('data-mission') || 'plate_person'; render(); });
      });
      Array.prototype.forEach.call(container.querySelectorAll('[data-scai="remote-shift"]'), function (b) {
        b.addEventListener('click', function () {
          remoteStart = b.getAttribute('data-start') || '06:00';
          remoteEnd = b.getAttribute('data-end') || '08:00';
          render();
        });
      });
      Array.prototype.forEach.call(container.querySelectorAll('[data-scai="remote-target-color"]'), function (b) {
        b.addEventListener('click', function () { remoteTargetColor = b.getAttribute('data-color') || ''; render(); });
      });
      var remTargetPlateIn = container.querySelector('[data-scai="remote-target-plate"]');
      if (remTargetPlateIn) remTargetPlateIn.addEventListener('input', function () { remoteTargetPlate = remTargetPlateIn.value; });
      Array.prototype.forEach.call(container.querySelectorAll('[data-scai="remote-preset"]'), function (b) {
        b.addEventListener('click', function () { remotePreset = b.getAttribute('data-preset') || 'all'; render(); });
      });
      var discBtn = container.querySelector('[data-scai="discover-cameras"]');
      if (discBtn) discBtn.addEventListener('click', function () {
        if (demoMode) return;
        discBtn.disabled = true;
        var hdrs = { 'Content-Type': 'application/json', 'X-SOC-Client': isRemoteConsole ? 'remote' : 'local' };
        var tok = getToken();
        if (tok) hdrs.Authorization = 'Bearer ' + tok;
        fetch('/api/cameras/discover', {
          method: 'POST',
          headers: hdrs,
          body: JSON.stringify({ maxChannels: 64 })
        }).then(function (r) { return r.json(); }).then(function (res) {
          if (res && res.discovery && cameraNode) cameraNode.cameraDiscovery = res.discovery;
          if (res && !res.ok && res.error) onFlash(res.error);
          else onFlash('เริ่มสแกนกล้องทั้งหมดใน NVR6 และแบ่งมุมอัตโนมัติแล้ว');
          render();
          setTimeout(function () { pollLiveStatus(); }, 1800);
        }).catch(function () {
          onFlash('สั่งสแกนกล้อง NVR6 ไม่สำเร็จ');
          render();
        });
      });
      var remCamSel = container.querySelector('[data-scai="remote-cam"]');
      if (remCamSel) remCamSel.addEventListener('change', function () { remoteCam = remCamSel.value; });
      var remDateIn = container.querySelector('[data-scai="remote-date"]');
      if (remDateIn) remDateIn.addEventListener('change', function () { remoteDate = remDateIn.value; });
      var remStartIn = container.querySelector('[data-scai="remote-start"]');
      if (remStartIn) remStartIn.addEventListener('change', function () { remoteStart = remStartIn.value; render(); });
      var remEndIn = container.querySelector('[data-scai="remote-end"]');
      if (remEndIn) remEndIn.addEventListener('change', function () { remoteEnd = remEndIn.value; render(); });
      var remStartBtn = container.querySelector('[data-scai="remote-start-btn"]');
      if (remStartBtn) remStartBtn.addEventListener('click', function () {
        if (!demoMode) sendRemoteCommand(remoteMode === 'test' ? 'snapshot' : 'start');
      });
      var remStopBtn = container.querySelector('[data-scai="remote-stop-btn"]');
      if (remStopBtn) remStopBtn.addEventListener('click', function () { if (!demoMode) sendRemoteCommand('stop'); });
      var remUpdateBtn = container.querySelector('[data-scai="remote-update-btn"]');
      if (remUpdateBtn) remUpdateBtn.addEventListener('click', function () { if (!demoMode) sendRemoteCommand('update'); });
      Array.prototype.forEach.call(container.querySelectorAll('[data-scai="zoom-live"]'), function (b) {
        b.addEventListener('click', function () { if ((demoMode ? demoLf : liveFrame) && (demoMode ? demoLf : liveFrame).img) { liveLightbox = true; render(); } });
      });

      Array.prototype.forEach.call(container.querySelectorAll('[data-scai="zoom-ev"]'), function (b) {
        b.addEventListener('click', function () { lightboxEv = findEv(b.getAttribute('data-id')); render(); });
      });
      Array.prototype.forEach.call(container.querySelectorAll('[data-scai="close-modal"]'), function (b) {
        b.addEventListener('click', function (e) {
          if (e.target === b || b.tagName === 'BUTTON') { lightboxEv = null; liveLightbox = false; storyboardEv = null; roiModalOpen = false; roiDraftPts = []; render(); }
        });
      });

      var openRoiBtn = container.querySelector('[data-scai="open-roi"]');
      if (openRoiBtn) openRoiBtn.addEventListener('click', async function () {
        roiModalOpen = true;
        roiDraftPts = [];
        render();
        try {
          var rz = await fetch('/api/camera-zones', { credentials: 'same-origin' });
          if (rz.ok) {
            var jd = await rz.json();
            cameraZones = jd.zones || {};
            fpZones = Array.isArray(jd.falsePositives) ? jd.falsePositives : [];
            if (roiModalOpen) render();
          }
        } catch (_) {}
      });

      Array.prototype.forEach.call(container.querySelectorAll('[data-scai="open-storyboard"]'), function (b) {
        b.addEventListener('click', function () {
          lightboxEv = null;
          storyboardEv = findEv(b.getAttribute('data-id'));
          render();
        });
      });

      var printSbBtn = container.querySelector('[data-scai="print-storyboard"]');
      if (printSbBtn && storyboardEv) printSbBtn.addEventListener('click', function () {
        var sbNormP = normalizePlate(storyboardEv.plate || '');
        var sbList = enriched.filter(function (x) {
          return sbNormP ? (normalizePlate(x.plate || '') === sbNormP) : (x.id === storyboardEv.id);
        }).slice().sort(function (a, b) { return (a.capturedAt || 0) - (b.capturedAt || 0); });
        if (!sbList.length) sbList = [storyboardEv];
        var win = window.open('', '_blank', 'width=960,height=760');
        if (!win) { onFlash('กรุณาอนุญาต Pop-up เพื่อพิมพ์รายงาน'); return; }
        var pHtml = '<!doctype html><html><head><meta charset="utf-8"><title>SOC Storyboard - ' + escapeHtml(storyboardEv.plate || '') + '</title>'
          + '<style>body{font-family:sans-serif;padding:18px;color:#0f172a}img{max-width:48%;border:1px solid #cbd5e1;border-radius:6px;margin-right:6px}.card{border:1px solid #cbd5e1;border-radius:8px;padding:10px;margin-bottom:12px;page-break-inside:avoid}</style></head><body>'
          + '<h2>รายงานสรุปเส้นทาง: ' + escapeHtml(storyboardEv.plate || 'ไม่พบป้าย') + ' (' + sbList.length + ' ช็อต)</h2>'
          + sbList.map(function (it, i) {
            return '<div class="card"><b>#' + (i + 1) + ' · ' + escapeHtml(formatTime(it.capturedAt)) + ' น. (' + escapeHtml(formatThaiDate(it.date)) + ')</b><div>' + escapeHtml(formatRoutePath(it)) + '</div><div style="margin-top:8px;">'
              + (it.carImg ? ('<img src="' + escapeHtml(it.carImg) + '">') : '')
              + (it.personImg ? ('<img src="' + escapeHtml(it.personImg) + '">') : '')
              + '</div></div>';
          }).join('')
          + '</body></html>';
        win.document.open(); win.document.write(pHtml); win.document.close();
        setTimeout(function () { try { win.print(); } catch (_) {} }, 250);
      });

      Array.prototype.forEach.call(container.querySelectorAll('[data-scai="mark-fp"]'), function (b) {
        b.addEventListener('click', async function () {
          var ev = findEv(b.getAttribute('data-id'));
          if (!ev) return;
          try {
            var rf = await fetch('/api/events/feedback', {
              method: 'POST',
              credentials: 'same-origin',
              headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({
                id: ev.id, date: ev.date, action: 'false_positive',
                camId: ev.parkCam || ev.entryCam || '', kind: ev.personImg ? 'person' : 'car',
                reason: 'ผู้ใช้กดจับผิดจากหน้ามอนิเตอร์'
              })
            });
            if (!rf.ok) throw new Error('HTTP ' + rf.status);
            events = events.filter(function (x) { return x.id !== ev.id; });
            render();
            onFlash('✓ ลบเคสและบันทึกจุดหลอกเพื่อสอน AI แล้ว');
          } catch (err) {
            onFlash('บันทึกจับผิดไม่สำเร็จ: ' + (err && err.message ? err.message : 'error'));
          }
        });
      });

      if (roiModalOpen) {
        var rSel = container.querySelector('[data-scai="roi-cam-select"]');
        if (rSel) rSel.addEventListener('change', function () { roiCamId = rSel.value; roiDraftPts = []; render(); });
        var rSnap = container.querySelector('[data-scai="roi-snap"]');
        if (rSnap) rSnap.addEventListener('click', function () {
          if (!roiCamId || demoMode) return;
          remoteCam = roiCamId;
          remoteCamPreset = 'one';
          sendRemoteCommand('snapshot');
          onFlash('📸 กำลังดึงภาพจากกล้อง ' + roiCamId + ' ...');
        });
        Array.prototype.forEach.call(container.querySelectorAll('[data-scai="roi-mode"]'), function (mb) {
          mb.addEventListener('click', function () { roiDrawMode = mb.getAttribute('data-mode'); roiDraftPts = []; render(); });
        });
        var rClosePoly = container.querySelector('[data-scai="roi-close-poly"]');
        if (rClosePoly) rClosePoly.addEventListener('click', function () {
          if (roiDraftPts.length < 3 || !roiCamId) return;
          var z = cameraZones[roiCamId] ? { include: (cameraZones[roiCamId].include || []).slice(), exclude: (cameraZones[roiCamId].exclude || []).slice() } : { include: [], exclude: [] };
          z[roiDrawMode].push(roiDraftPts.slice());
          cameraZones[roiCamId] = z;
          roiDraftPts = [];
          render();
        });
        var rClear = container.querySelector('[data-scai="roi-clear"]');
        if (rClear) rClear.addEventListener('click', async function () {
          if (!roiCamId) return;
          delete cameraZones[roiCamId];
          roiDraftPts = [];
          try {
            await fetch('/api/camera-zones', {
              method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ action: 'clear', camId: roiCamId })
            });
            onFlash('✓ ล้างโซนกล้อง ' + roiCamId + ' แล้ว');
          } catch (_) {}
          render();
        });
        var rSave = container.querySelector('[data-scai="roi-save"]');
        if (rSave) rSave.addEventListener('click', async function () {
          if (!roiCamId) return;
          var z = cameraZones[roiCamId] || { include: [], exclude: [] };
          try {
            var rs = await fetch('/api/camera-zones', {
              method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' },
              body: JSON.stringify({ camId: roiCamId, include: z.include || [], exclude: z.exclude || [] })
            });
            if (!rs.ok) throw new Error('HTTP ' + rs.status);
            var js = await rs.json();
            cameraZones = js.zones || cameraZones;
            onFlash('✓ บันทึกโซน ROI กล้อง ' + roiCamId + ' แล้ว');
          } catch (err) {
            onFlash('บันทึกโซนไม่สำเร็จ: ' + (err && err.message ? err.message : 'error'));
          }
          render();
        });
        var rCanvas = container.querySelector('[data-scai="roi-canvas"]');
        if (rCanvas && rCanvas.getContext) {
          var rctx = rCanvas.getContext('2d');
          var drawRoiCanvas = function (bgImg) {
            rctx.clearRect(0, 0, rCanvas.width, rCanvas.height);
            rctx.fillStyle = '#0f172a';
            rctx.fillRect(0, 0, rCanvas.width, rCanvas.height);
            if (bgImg) {
              try { rctx.drawImage(bgImg, 0, 0, rCanvas.width, rCanvas.height); } catch (_) {}
            } else {
              rctx.strokeStyle = 'rgba(148,163,184,0.22)';
              rctx.lineWidth = 1;
              for (var gi = 1; gi < 4; gi++) {
                var gx = (rCanvas.width / 4) * gi, gy = (rCanvas.height / 4) * gi;
                rctx.beginPath(); rctx.moveTo(gx, 0); rctx.lineTo(gx, rCanvas.height); rctx.stroke();
                rctx.beginPath(); rctx.moveTo(0, gy); rctx.lineTo(rCanvas.width, gy); rctx.stroke();
              }
              rctx.fillStyle = '#cbd5e1';
              rctx.font = '14px sans-serif';
              rctx.textAlign = 'center';
              rctx.fillText('คลิกปักจุดบนภาพนี้ (≥3 จุด) หรือกด 📸 ดึงภาพกล้องนี้', rCanvas.width / 2, rCanvas.height / 2);
            }
            var zc = cameraZones[roiCamId] || { include: [], exclude: [] };
            var drawPolys = function (polys, stroke, fill) {
              (polys || []).forEach(function (poly) {
                if (!poly || poly.length < 3) return;
                rctx.beginPath();
                poly.forEach(function (pt, idx) {
                  var px = pt[0] * rCanvas.width, py = pt[1] * rCanvas.height;
                  if (idx === 0) rctx.moveTo(px, py); else rctx.lineTo(px, py);
                });
                rctx.closePath(); rctx.fillStyle = fill; rctx.fill(); rctx.strokeStyle = stroke; rctx.lineWidth = 2; rctx.stroke();
              });
            };
            drawPolys(zc.include, '#22c55e', 'rgba(34,197,94,0.18)');
            drawPolys(zc.exclude, '#ef4444', 'rgba(239,68,68,0.22)');
            if (roiDraftPts.length > 0) {
              rctx.beginPath();
              roiDraftPts.forEach(function (pt, idx) {
                var px = pt[0] * rCanvas.width, py = pt[1] * rCanvas.height;
                if (idx === 0) rctx.moveTo(px, py); else rctx.lineTo(px, py);
              });
              rctx.strokeStyle = roiDrawMode === 'include' ? '#4ade80' : '#f87171';
              rctx.lineWidth = 2; rctx.stroke();
              roiDraftPts.forEach(function (pt) {
                rctx.fillStyle = '#fff';
                rctx.fillRect(pt[0] * rCanvas.width - 3, pt[1] * rCanvas.height - 3, 6, 6);
              });
            }
          };
          var bgSrc = (camFrames && camFrames[roiCamId] && camFrames[roiCamId].img) ? camFrames[roiCamId].img : ((liveFrame && liveFrame.img) ? liveFrame.img : '');
          if (bgSrc) {
            var im = new Image();
            im.onload = function () { drawRoiCanvas(im); };
            im.src = bgSrc;
          }
          drawRoiCanvas(null);
          rCanvas.addEventListener('click', function (ev) {
            var rect = rCanvas.getBoundingClientRect();
            var nx = Math.max(0, Math.min(1, (ev.clientX - rect.left) / (rect.width || 1)));
            var ny = Math.max(0, Math.min(1, (ev.clientY - rect.top) / (rect.height || 1)));
            roiDraftPts.push([Math.round(nx * 10000) / 10000, Math.round(ny * 10000) / 10000]);
            render();
          });
        }
      }

      Array.prototype.forEach.call(container.querySelectorAll('[data-scai="set-status"]'), function (b) {
        b.addEventListener('click', function () {
          var ev = findEv(b.getAttribute('data-id'));
          var nextSt = b.getAttribute('data-status');
          patchEvent(ev, { status: ev && ev.status === nextSt ? 'pending' : nextSt });
        });
      });
      Array.prototype.forEach.call(container.querySelectorAll('[data-scai="open-edit"]'), function (b) {
        b.addEventListener('click', function () {
          var ev = findEv(b.getAttribute('data-id'));
          if (!ev) return;
          editingId = ev.id;
          editDraft = { plate: ev.plate || '', staffName: ev.staffName || '', note: ev.note || '' };
          render();
        });
      });
      var edPlate = container.querySelector('[data-scai="edit-plate"]');
      if (edPlate) edPlate.addEventListener('input', function () { editDraft.plate = edPlate.value; });
      var edStaff = container.querySelector('[data-scai="edit-staff"]');
      if (edStaff) edStaff.addEventListener('input', function () { editDraft.staffName = edStaff.value; });
      var edNote = container.querySelector('[data-scai="edit-note"]');
      if (edNote) edNote.addEventListener('input', function () { editDraft.note = edNote.value; });

      var saveEditBtn = container.querySelector('[data-scai="save-edit"]');
      if (saveEditBtn) saveEditBtn.addEventListener('click', function () {
        var ev = findEv(saveEditBtn.getAttribute('data-id'));
        var oldPlate = ev ? (ev.plate || '') : '';
        var newPlate = editDraft.plate || '';
        editingId = '';
        patchEvent(ev, { plate: newPlate, staffName: editDraft.staffName, isStaff: !!editDraft.staffName.trim(), note: editDraft.note });
        if (ev && !demoMode && newPlate && newPlate !== oldPlate) {
          fetch('/api/events/feedback', {
            method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ id: ev.id, date: ev.date, action: 'correct_plate', plate: newPlate })
          }).catch(function () {});
        }
      });
      var cancelEditBtn = container.querySelector('[data-scai="cancel-edit"]');
      if (cancelEditBtn) cancelEditBtn.addEventListener('click', function () { editingId = ''; render(); });

      Array.prototype.forEach.call(container.querySelectorAll('[data-scai="del-ev"]'), function (b) {
        b.addEventListener('click', async function () {
          var ev = findEv(b.getAttribute('data-id'));
          if (!ev) return;
          if (ev.source === 'local-import') {
            events = events.filter(function (x) { return x.id !== ev.id; });
            render();
            return;
          }
          try {
            await callApi({ action: 'delete', id: ev.id, date: ev.date });
            events = events.filter(function (x) { return x.id !== ev.id; });
            render();
            onFlash('✓ ลบรายการตรวจจับแล้ว');
          } catch (err) {
            onFlash('ลบไม่สำเร็จ: ' + (err && err.message ? err.message : 'error'));
          }
        });
      });

      if (activeKey) {
        var restore = container.querySelector('[data-scai="' + activeKey + '"]');
        if (restore && restore.focus) {
          try { restore.focus({ preventScroll: true }); } catch (_) { restore.focus(); }
          if (activeSel && restore.setSelectionRange) {
            try { restore.setSelectionRange(activeSel.start, activeSel.end); } catch (_) {}
          }
        }
      }
      if (typeof window !== 'undefined' && typeof window.scrollTo === 'function') {
        var nowY = window.scrollY || window.pageYOffset || 0;
        if (Math.abs(nowY - prevScrollY) > 2) window.scrollTo(prevScrollX, prevScrollY);
      }
    }

    render();
    loadEvents(false);
    loadStaffFromServer();
    loadSettingsFromServer(false);
    updateConnBannerInPlace();
    var onNetOnline = function () {
      if (!destroyed && !demoMode) resyncAllFromCamera('network-online');
    };
    var onVisChange = function () {
      if (destroyed || demoMode || typeof document === 'undefined') return;
      if (document.hidden) {
        lastHiddenAt = Date.now();
      } else if (lastHiddenAt && (Date.now() - lastHiddenAt) > 5000) {
        pollLiveStatus();
      }
    };
    if (typeof window !== 'undefined' && window.addEventListener) window.addEventListener('online', onNetOnline);
    if (typeof document !== 'undefined' && document.addEventListener) document.addEventListener('visibilitychange', onVisChange);
    // Idle timer: lightweight live_status every 3s for fast reconnect & Camera/Control parity
    var pollTimer = setInterval(function () {
      if (destroyed || demoMode || lightboxEv || liveLightbox) return;
      if (editingId && connState === 'online') return;
      if (typeof document !== 'undefined' && document.hidden) return;
      var st = agentStatus && agentStatus.state;
      var recentlySent = (Date.now() - lastCmdSentAt) < 45000;
      if (st !== 'running' && st !== 'installing' && !recentlySent) {
        pollLiveStatus();
      }
    }, 3000);
    // Live timer: smooth ~1s live preview updates over local LAN
    var livePollTimer = setInterval(function () {
      if (destroyed) return;
      if (typeof document !== 'undefined' && document.hidden) return;
      if (demoMode) {
        if (!liveLightbox && !lightboxEv && scrubSeq === null) {
          demoTick++;
          if (demoTick % 2 === 0) {
            var dLf = buildDemoLiveFrame(demoTick);
            patchLiveDomInPlace({
              state: 'running', mode: 'playback', currentCam: dLf.cam, doneCams: 0, totalCams: 1,
              startedAt: Date.now() - 135000, clipTime: dLf.clipTime, masterClock: dLf.clipTime,
              activeEyes: ['FD-OD-2-1', 'FD-OD-2-2', 'FD-OD-2-7'], cpuPct: 42, speedCap: 16, dedupSkipped: 3,
              verifyAudit: { state: 'verified', totalChecks: 2, doneChecks: 2, recovered: 1, summary: '✓ ตรวจทวนซ้ำครบ 2 จุด · เก็บตกเพิ่ม 1 เคส' },
              progressPct: dLf.progressPct, etaSec: dLf.etaSec, message: dLf.message, currentSpeed: 1, speedMode: 'auto'
            }, dLf, null, null, null, null);
          }
        }
        return;
      }
      var st = agentStatus && agentStatus.state;
      var recentlySent = (Date.now() - lastCmdSentAt) < 45000;
      if (st === 'running' || st === 'installing' || recentlySent) {
        pollLiveStatus();
      }
    }, 1000);

    if (!demoMode) {
      brainInitTimer = setTimeout(function () { if (!destroyed) syncBrainToControlVault(false); }, 15000);
      brainSyncTimer = setInterval(function () {
        if (destroyed || demoMode) return;
        syncBrainToControlVault(false);
      }, 10 * 60 * 1000);
    }

    return {
      refresh: function () { loadEvents(false); },
      destroy: function () {
        destroyed = true;
        clearInterval(pollTimer);
        clearInterval(livePollTimer);
        clearTimeout(syncBannerTimer);
        clearTimeout(brainInitTimer);
        clearInterval(brainSyncTimer);
        if (typeof window !== 'undefined' && window.removeEventListener) window.removeEventListener('online', onNetOnline);
        if (typeof document !== 'undefined' && document.removeEventListener) document.removeEventListener('visibilitychange', onVisChange);
        container.innerHTML = '';
      }
    };
  }

  var api = {
    NVR_IP: NVR_IP,
    CAMERAS: CAMERAS,
    normalizePlate: normalizePlate,
    parseStaffLines: parseStaffLines,
    matchStaff: matchStaff,
    enrichEvents: enrichEvents,
    computeStats: computeStats,
    filterEvents: filterEvents,
    resolveRemoteCameras: resolveRemoteCameras,
    calcRangeMinutes: calcRangeMinutes,
    formatDurationThai: formatDurationThai,
    estimateJobTiming: estimateJobTiming,
    formatRoutePath: formatRoutePath,
    buildSampleEvents: buildSampleEvents,
    buildAgentSnippet: buildAgentSnippet,
    mount: mount
  };

  if (typeof module !== 'undefined' && module.exports) module.exports = api;
  root.SOCCctvAi = api;
})(typeof window !== 'undefined' ? window : globalThis);
