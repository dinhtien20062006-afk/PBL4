import { useEffect, useMemo, useState } from 'react'
import { toast } from 'react-toastify'
import { Activity, KeyRound, Mail, Minus, Plus, RotateCcw, Save, ShieldCheck, ShieldOff, Timer } from 'lucide-react'
import { getThresholds, saveThresholds, errorMessage } from '../api'
import './Config.css'

const DEFAULTS = {
  spam_per_minute: 50,
  brute_force_attempts: 5,
  syn_packets_per_second: 50,
  block_duration_seconds: 900,
  auto_block_enabled: 1,
}

// Mỗi ngưỡng: icon, khoảng trượt (slider), đơn vị. Ô nhập vẫn cho gõ vượt khoảng trượt.
const FIELDS = [
  {
    key: 'syn_packets_per_second', icon: Activity, tone: 'crit', title: 'SYN Flood',
    hint: 'Số gói TCP SYN / giây từ một IP tới cổng mail (25, 110).',
    unit: 'gói SYN / giây', min: 1, max: 500, step: 5,
  },
  {
    key: 'brute_force_attempts', icon: KeyRound, tone: 'warn', title: 'Brute-force mật khẩu',
    hint: 'Số lần đăng nhập sai SMTP/POP3 từ một IP trong cửa sổ 60 giây.',
    unit: 'lần sai / phút', min: 1, max: 100, step: 1,
  },
  {
    key: 'spam_per_minute', icon: Mail, tone: 'info', title: 'Spam Mail',
    hint: 'Số lệnh MAIL FROM hoặc lỗi 550 (dò tài khoản) từ một IP trong 60 giây.',
    unit: 'sự kiện / phút', min: 1, max: 300, step: 5,
  },
]

const PRESETS = [
  { id: 'loose', label: 'Nới lỏng', desc: 'Ít chặn nhầm', values: { syn_packets_per_second: 150, brute_force_attempts: 15, spam_per_minute: 100 } },
  { id: 'balanced', label: 'Cân bằng', desc: 'Khuyến nghị', values: { syn_packets_per_second: 50, brute_force_attempts: 5, spam_per_minute: 50 } },
  { id: 'strict', label: 'Nghiêm ngặt', desc: 'Chặn sớm', values: { syn_packets_per_second: 20, brute_force_attempts: 3, spam_per_minute: 20 } },
]

const DURATIONS = [
  { label: '5 phút', value: 300 },
  { label: '15 phút', value: 900 },
  { label: '1 giờ', value: 3600 },
  { label: '24 giờ', value: 86400 },
]

function humanDuration(sec) {
  if (!Number.isFinite(sec) || sec < 1) return '—'
  const d = Math.floor(sec / 86400)
  const h = Math.floor((sec % 86400) / 3600)
  const m = Math.floor((sec % 3600) / 60)
  const s = sec % 60
  const parts = []
  if (d) parts.push(`${d} ngày`)
  if (h) parts.push(`${h} giờ`)
  if (m) parts.push(`${m} phút`)
  if (s && !d && !h) parts.push(`${s} giây`)
  return parts.join(' ')
}

const clamp = (n, lo, hi) => Math.min(hi, Math.max(lo, n))

function NumberStepper({ id, value, min, step, onChange }) {
  const set = (n) => onChange(clamp(Math.round(Number.isFinite(n) ? n : min), min, 1000000))
  return (
    <div className="stepper">
      <button type="button" aria-label="Giảm" onClick={() => set(value - step)} disabled={value <= min}><Minus size={15} /></button>
      <input id={id} type="number" inputMode="numeric" min={min} value={value}
        onChange={(e) => set(e.target.value === '' ? min : Number(e.target.value))} />
      <button type="button" aria-label="Tăng" onClick={() => set(value + step)}><Plus size={15} /></button>
    </div>
  )
}

function ThresholdCard({ field, value, saved, onChange }) {
  const { key, icon: Icon, tone, title, hint, unit, min, max, step } = field
  const dirty = value !== saved
  const pct = clamp(((value - min) / (max - min)) * 100, 0, 100)
  return (
    <article className={`thr-card tone-${tone}${dirty ? ' is-dirty' : ''}`}>
      <header className="thr-head">
        <span className="thr-icon"><Icon size={19} /></span>
        <div>
          <h4>{title}{dirty && <span className="thr-dot" title="Chưa lưu" />}</h4>
          <p>{hint}</p>
        </div>
      </header>
      <div className="thr-value-row">
        <NumberStepper id={key} value={value} min={min} step={step} onChange={onChange} />
        <span className="thr-unit">{unit}</span>
      </div>
      <input
        className="thr-range" type="range" min={min} max={max} step={step}
        value={clamp(value, min, max)} aria-label={`${title} — thanh trượt`}
        style={{ '--pct': `${pct}%` }}
        onChange={(e) => onChange(Number(e.target.value))}
      />
      <div className="thr-scale"><span>{min}</span><span>mặc định {DEFAULTS[key]}</span><span>{max}+</span></div>
    </article>
  )
}

// Đọc/ghi ngưỡng qua GET/PUT /api/config/thresholds (bảng system_config). Engine tự đồng bộ mỗi 10 giây.
function Config() {
  const [saved, setSaved] = useState(null)
  const [values, setValues] = useState(null)
  const [loadError, setLoadError] = useState('')
  const [saving, setSaving] = useState(false)

  useEffect(() => {
    getThresholds()
      .then((res) => {
        const data = { ...DEFAULTS, ...res.data.data }
        setSaved(data)
        setValues(data)
      })
      .catch((e) => setLoadError(errorMessage(e, 'Không tải được cấu hình từ Backend.')))
  }, [])

  const dirty = useMemo(
    () => !!values && Object.keys(DEFAULTS).some((k) => values[k] !== saved[k]),
    [values, saved],
  )
  const activePreset = values && PRESETS.find((p) => Object.entries(p.values).every(([k, v]) => values[k] === v))?.id

  const set = (key, v) => setValues((prev) => ({ ...prev, [key]: v }))
  const applyPreset = (p) => setValues((prev) => ({ ...prev, ...p.values }))

  async function handleSave() {
    setSaving(true)
    try {
      const res = await saveThresholds(values)
      const data = { ...DEFAULTS, ...res.data.data }
      setSaved(data)
      setValues(data)
      toast.success('Đã lưu ngưỡng. Engine sẽ áp dụng trong vòng 10 giây.')
    } catch (e) {
      toast.error(errorMessage(e, 'Lưu thất bại. Kiểm tra lại giá trị nhập.'))
    } finally {
      setSaving(false)
    }
  }

  if (!values) {
    return <p className="empty-state">{loadError || 'Đang tải…'}</p>
  }

  const auto = values.auto_block_enabled === 1

  return (
    <div className="config-page">
      <section className={`policy-hero${auto ? ' is-on' : ' is-off'}`}>
        <span className="policy-icon">{auto ? <ShieldCheck size={26} /> : <ShieldOff size={26} />}</span>
        <div className="policy-text">
          <h3>{auto ? 'Tự động chặn đang BẬT' : 'Chế độ chỉ giám sát'}</h3>
          <p>
            {auto
              ? <>IP vượt ngưỡng bị chặn ngay trên Windows Firewall và tự gỡ sau <b>{humanDuration(values.block_duration_seconds)}</b>.</>
              : 'IP vượt ngưỡng chỉ sinh cảnh báo, không bị chặn. Bạn có thể chặn thủ công ở trang Quản lý IP.'}
          </p>
        </div>
        <label className="switch" title="Bật/tắt tự động chặn">
          <input type="checkbox" checked={auto} onChange={(e) => set('auto_block_enabled', e.target.checked ? 1 : 0)} />
          <span className="switch-track"><span className="switch-thumb" /></span>
          <span className="sr-only">Tự động chặn</span>
        </label>
      </section>

      <section className="panel">
        <div className="panel-header">
          <div>
            <h3>Mức độ nhạy</h3>
            <p className="panel-sub">Chọn nhanh bộ ngưỡng, sau đó tinh chỉnh từng loại tấn công bên dưới.</p>
          </div>
        </div>
        <div className="preset-row" role="radiogroup" aria-label="Mức độ nhạy">
          {PRESETS.map((p) => (
            <button key={p.id} type="button" role="radio" aria-checked={activePreset === p.id}
              className={`preset${activePreset === p.id ? ' is-active' : ''}`} onClick={() => applyPreset(p)}>
              <strong>{p.label}</strong>
              <span>{p.desc}</span>
            </button>
          ))}
        </div>
      </section>

      <div className="thr-grid">
        {FIELDS.map((f) => (
          <ThresholdCard key={f.key} field={f} value={values[f.key]} saved={saved[f.key]} onChange={(v) => set(f.key, v)} />
        ))}

        <article className={`thr-card tone-ok${values.block_duration_seconds !== saved.block_duration_seconds ? ' is-dirty' : ''}`}>
          <header className="thr-head">
            <span className="thr-icon"><Timer size={19} /></span>
            <div>
              <h4>Thời gian chặn tự động{values.block_duration_seconds !== saved.block_duration_seconds && <span className="thr-dot" title="Chưa lưu" />}</h4>
              <p>IP do engine tự chặn sẽ được gỡ sau khoảng này. IP chặn thủ công giữ vĩnh viễn.</p>
            </div>
          </header>
          <div className="thr-value-row">
            <NumberStepper id="block_duration_seconds" value={values.block_duration_seconds} min={1} step={60}
              onChange={(v) => set('block_duration_seconds', v)} />
            <span className="thr-unit">giây · {humanDuration(values.block_duration_seconds)}</span>
          </div>
          <div className="chip-row">
            {DURATIONS.map((d) => (
              <button key={d.value} type="button"
                className={`chip${values.block_duration_seconds === d.value ? ' is-active' : ''}`}
                onClick={() => set('block_duration_seconds', d.value)}>{d.label}</button>
            ))}
          </div>
        </article>
      </div>

      <div className={`save-bar${dirty ? ' is-visible' : ''}`} role="region" aria-label="Lưu cấu hình" aria-hidden={!dirty}>
        <span className="save-bar-text"><span className="thr-dot" /> Có thay đổi chưa lưu</span>
        <div className="save-bar-actions">
          <button type="button" className="btn" onClick={() => setValues(saved)} disabled={saving || !dirty} tabIndex={dirty ? 0 : -1}>
            <RotateCcw size={14} /> Hoàn tác
          </button>
          <button type="button" className="btn btn-primary" onClick={handleSave} disabled={saving || !dirty} tabIndex={dirty ? 0 : -1}>
            <Save size={14} /> {saving ? 'Đang lưu…' : 'Lưu cấu hình'}
          </button>
        </div>
      </div>
    </div>
  )
}

export default Config
