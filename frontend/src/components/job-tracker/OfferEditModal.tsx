import { useEffect, useRef, useState } from 'react'
import dayjs from 'dayjs'
import { X } from 'lucide-react'
import type { Application, Offer } from './types'

type Props = {
  open: boolean
  application: Application | null
  offer: Offer | null
  onClose: () => void
  onSave: (payload: Record<string, unknown>) => Promise<void>
}

export default function OfferEditModal({ open, application, offer, onClose, onSave }: Props) {
  const [baseSalary, setBaseSalary] = useState('')
  const [totalPkg, setTotalPkg] = useState('')
  const [bonus, setBonus] = useState('')
  const [equity, setEquity] = useState('')
  const [benefitsText, setBenefitsText] = useState('')
  const [wfh, setWfh] = useState('')
  const [location, setLocation] = useState('')
  const [pros, setPros] = useState('')
  const [cons, setCons] = useState('')
  const [deadline, setDeadline] = useState('')
  const [saving, setSaving] = useState(false)
  const [saveError, setSaveError] = useState<string | null>(null)
  const savingRef = useRef(false)

  const applicationId = application?.id ?? null
  const offerId = offer?.id ?? null
  const loadedSnapshotRef = useRef('')

  // 依赖只认「哪条记录」：父级每次 load() 都会重建 application/offer 对象，
  // 用对象身份当依赖会让正在填的 Offer 表单被服务端值重置（输一半跳回去）
  useEffect(() => {
    if (!open || !application) return
    setSaveError(null)
    const next = offer
      ? {
          baseSalary: offer.base_salary,
          totalPkg: offer.total_pkg_note,
          bonus: offer.bonus,
          equity: offer.equity,
          benefitsText: (offer.benefits || []).join('\n'),
          wfh: offer.wfh,
          location: offer.location,
          pros: offer.pros,
          cons: offer.cons,
          deadline:
            offer.deadline != null
              ? dayjs.unix(Math.floor(offer.deadline)).format('YYYY-MM-DD')
              : '',
        }
      : {
          baseSalary: '',
          totalPkg: '',
          bonus: '',
          equity: '',
          benefitsText: '',
          wfh: '',
          location: application.city || '',
          pros: '',
          cons: '',
          deadline: '',
        }
    setBaseSalary(next.baseSalary)
    setTotalPkg(next.totalPkg)
    setBonus(next.bonus)
    setEquity(next.equity)
    setBenefitsText(next.benefitsText)
    setWfh(next.wfh)
    setLocation(next.location)
    setPros(next.pros)
    setCons(next.cons)
    setDeadline(next.deadline)
    loadedSnapshotRef.current = JSON.stringify(next)
  }, [open, applicationId, offerId])

  if (!open || !application) return null

  const currentSnapshot = JSON.stringify({
    baseSalary,
    totalPkg,
    bonus,
    equity,
    benefitsText,
    wfh,
    location,
    pros,
    cons,
    deadline,
  })
  // ✕ 与「取消」语义不同：取消就是明确丢弃，✕ 更像"先关掉"，有改动时确认一次
  const requestClose = () => {
    if (saving) return
    if (
      currentSnapshot !== loadedSnapshotRef.current &&
      !window.confirm('Offer 还没保存，关闭后会丢失修改。继续？')
    ) {
      return
    }
    onClose()
  }

  const submit = async () => {
    if (savingRef.current) return
    savingRef.current = true
    setSaving(true)
    setSaveError(null)
    try {
      const benefits = benefitsText
        .split('\n')
        .map((x) => x.trim())
        .filter(Boolean)
      await onSave({
        application_id: application.id,
        base_salary: baseSalary,
        total_pkg_note: totalPkg,
        bonus,
        equity,
        benefits,
        wfh,
        location,
        pros,
        cons,
        deadline: deadline ? dayjs(deadline).unix() : null,
      })
      onClose()
    } catch (error) {
      setSaveError(error instanceof Error && error.message ? error.message : '保存 Offer 失败，请重试')
    } finally {
      savingRef.current = false
      setSaving(false)
    }
  }

  return (
    <div className="fixed inset-0 z-[100] flex items-center justify-center p-4 bg-black/55 backdrop-blur-sm">
      <div className="w-full max-w-lg max-h-[90vh] overflow-y-auto rounded-2xl border border-bg-hover bg-bg-secondary shadow-2xl">
        <div className="flex items-center justify-between px-5 py-4 border-b border-bg-hover">
          <div>
            <h2 className="text-sm font-bold text-text-primary">Offer 详情</h2>
            <p className="text-xs text-text-muted mt-0.5">
              {application.company} · {application.position}
            </p>
          </div>
          <button
            type="button"
            onClick={requestClose}
            disabled={saving}
            className="p-2 rounded-lg hover:bg-bg-tertiary text-text-muted"
            aria-label="关闭"
          >
            <X className="w-4 h-4" />
          </button>
        </div>
        <div className="p-5 space-y-3">
          <Field label="月薪 / 基数">
            <input
              className="input-jt"
              value={baseSalary}
              onChange={(e) => setBaseSalary(e.target.value)}
              placeholder="如 35k×16"
            />
          </Field>
          <Field label="总包说明">
            <input className="input-jt" value={totalPkg} onChange={(e) => setTotalPkg(e.target.value)} />
          </Field>
          <div className="grid grid-cols-2 gap-3">
            <Field label="奖金">
              <input className="input-jt" value={bonus} onChange={(e) => setBonus(e.target.value)} />
            </Field>
            <Field label="股权">
              <input className="input-jt" value={equity} onChange={(e) => setEquity(e.target.value)} />
            </Field>
          </div>
          <Field label="福利（每行一条）">
            <textarea
              className="input-jt min-h-[72px] resize-y"
              value={benefitsText}
              onChange={(e) => setBenefitsText(e.target.value)}
            />
          </Field>
          <div className="grid grid-cols-2 gap-3">
            <Field label="办公 / 远程">
              <input className="input-jt" value={wfh} onChange={(e) => setWfh(e.target.value)} />
            </Field>
            <Field label="工作地点">
              <input className="input-jt" value={location} onChange={(e) => setLocation(e.target.value)} />
            </Field>
          </div>
          <Field label="优点">
            <textarea className="input-jt min-h-[56px]" value={pros} onChange={(e) => setPros(e.target.value)} />
          </Field>
          <Field label="顾虑">
            <textarea className="input-jt min-h-[56px]" value={cons} onChange={(e) => setCons(e.target.value)} />
          </Field>
          <Field label="答复截止">
            <input
              type="date"
              className="input-jt"
              value={deadline}
              onChange={(e) => setDeadline(e.target.value)}
            />
          </Field>
        </div>
        <div className="flex items-center justify-between gap-3 px-5 py-4 border-t border-bg-hover bg-bg-tertiary/20">
          {saveError ? <p role="alert" className="min-w-0 text-xs text-accent-red">{saveError}</p> : <span />}
          <div className="flex shrink-0 gap-2">
            <button type="button" onClick={onClose} disabled={saving} className="px-4 py-2 text-xs rounded-xl border border-bg-hover hover:bg-bg-tertiary disabled:opacity-50">
              取消
            </button>
            <button
              type="button"
              disabled={saving}
              onClick={submit}
              className="px-4 py-2 text-xs rounded-xl bg-accent-blue text-white font-medium disabled:opacity-50"
            >
              {saving ? '保存中…' : '保存'}
            </button>
          </div>
        </div>
      </div>
      <style>{`
        .input-jt {
          width: 100%;
          background: rgb(var(--c-bg-tertiary));
          color: rgb(var(--c-text-primary));
          font-size: 0.75rem;
          border-radius: 0.5rem;
          padding: 0.5rem 0.75rem;
          border: 1px solid rgb(var(--c-bg-hover));
          outline: none;
        }
        .input-jt:focus { border-color: rgb(var(--c-accent-blue)); }
      `}</style>
    </div>
  )
}

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="space-y-1">
      <label className="text-[10px] font-semibold text-text-muted uppercase tracking-wide">{label}</label>
      {children}
    </div>
  )
}
