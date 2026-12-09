import { Alert, Badge, Button, Checkbox, Group, Loader, SegmentedControl, Stack, Text, Title, Tooltip } from '@mantine/core';
import { IconDownload, IconInfoCircle, IconMovie } from '@tabler/icons-react';
import { useQuery } from '@tanstack/react-query';
import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { Link } from 'react-router-dom';

import { api, ref } from '../api';

interface Original {
  id: number; kind: 'photo' | 'video'; item_id: number; item_title: string; item_status: string; seq: number;
  name: string; size: number; shot_at: number | null; received_at: number; thumb: string | null; url: string;
}

interface Box { x0: number; y0: number; x1: number; y1: number }   // page coordinates

const mb = (b: number) => (b >= 1e9 ? `${(b / 1e9).toFixed(2)} GB` : `${(b / 1e6).toFixed(1)} MB`);

/** Every camera original still on the server, as the camera sent it. Pick with click, Ctrl/Cmd-click, Shift-click
 *  or by dragging a box, then download them unaltered (one file as is, several in a zip). */
export function OriginalsPage() {
  const [kind, setKind] = useState('photo');
  const { data, isLoading } = useQuery({ queryKey: ['originals', kind], queryFn: () => api<Original[]>(`/api/originals?kind=${kind}`) });
  const files = useMemo(() => data ?? [], [data]);
  const [sel, setSel] = useState<Set<number>>(new Set());
  const anchor = useRef<number | null>(null);               // index the last plain/ctrl click was on, for Shift ranges
  const cards = useRef(new Map<number, HTMLDivElement>());
  const [box, setBox] = useState<Box | null>(null);

  useEffect(() => { setSel(new Set()); anchor.current = null; }, [kind]);

  const groups = useMemo(() => {
    const out: { key: number; files: { f: Original; i: number }[] }[] = [];
    files.forEach((f, i) => {
      const last = out[out.length - 1];
      if (last && last.key === f.item_id) last.files.push({ f, i });
      else out.push({ key: f.item_id, files: [{ f, i }] });
    });
    return out;
  }, [files]);

  const click = (e: React.MouseEvent, i: number) => {
    const id = files[i].id;
    const multi = e.ctrlKey || e.metaKey;
    if (e.shiftKey && anchor.current !== null) {
      const [a, b] = [Math.min(anchor.current, i), Math.max(anchor.current, i)];
      const range = files.slice(a, b + 1).map((f) => f.id);
      setSel((s) => new Set(multi ? [...s, ...range] : range));
      return;
    }
    if (multi) setSel((s) => { const n = new Set(s); n.has(id) ? n.delete(id) : n.add(id); return n; });
    else setSel(new Set([id]));
    anchor.current = i;
  };
  const toggle = (i: number) => {
    const id = files[i].id;
    setSel((s) => { const n = new Set(s); n.has(id) ? n.delete(id) : n.add(id); return n; });
    anchor.current = i;
  };

  // ---- marquee: drag from anywhere in the grid; Ctrl/Cmd/Shift adds to what is already picked ----
  const drag = useRef<{ start: { x: number; y: number }; base: Set<number>; moved: boolean; pointer: { x: number; y: number } } | null>(null);
  const hits = useCallback((b: Box) => {
    const [l, r, t, btm] = [Math.min(b.x0, b.x1), Math.max(b.x0, b.x1), Math.min(b.y0, b.y1), Math.max(b.y0, b.y1)];
    const ids: number[] = [];
    cards.current.forEach((el, id) => {
      const rc = el.getBoundingClientRect();
      const [cl, ct] = [rc.left + window.scrollX, rc.top + window.scrollY];
      if (cl < r && cl + rc.width > l && ct < btm && ct + rc.height > t) ids.push(id);
    });
    return ids;
  }, []);

  const onDown = (e: React.PointerEvent) => {
    if (e.button !== 0) return;
    if ((e.target as HTMLElement).closest('input, a, button')) return;
    const keep = e.ctrlKey || e.metaKey || e.shiftKey;
    drag.current = { start: { x: e.pageX, y: e.pageY }, base: keep ? new Set(sel) : new Set(), moved: false,
                     pointer: { x: e.clientX, y: e.clientY } };
  };
  useEffect(() => {
    const update = (px: number, py: number) => {
      const d = drag.current!;
      const b = { x0: d.start.x, y0: d.start.y, x1: px, y1: py };
      setBox(b);
      setSel(new Set([...d.base, ...hits(b)]));
    };
    const move = (e: PointerEvent) => {
      const d = drag.current;
      if (!d) return;
      d.pointer = { x: e.clientX, y: e.clientY };
      if (!d.moved && Math.hypot(e.pageX - d.start.x, e.pageY - d.start.y) < 6) return;   // a click, not a drag
      if (!d.moved) { d.moved = true; window.getSelection()?.removeAllRanges(); }
      update(e.pageX, e.pageY);
    };
    const up = () => {
      const d = drag.current;
      drag.current = null;
      setBox(null);
      if (d?.moved) {                                     // the click that ends a drag doesn't also pick a card
        suppressClick.current = true;
        window.setTimeout(() => { suppressClick.current = false; }, 0);
      }
    };
    // scroll the page while dragging near its top or bottom edge
    const timer = window.setInterval(() => {
      const d = drag.current;
      if (!d?.moved) return;
      const edge = 60;
      const dy = d.pointer.y < edge ? -(edge - d.pointer.y) : d.pointer.y > window.innerHeight - edge ? d.pointer.y - (window.innerHeight - edge) : 0;
      if (dy) { window.scrollBy(0, dy / 2); update(d.pointer.x + window.scrollX, d.pointer.y + window.scrollY); }
    }, 30);
    window.addEventListener('pointermove', move);
    window.addEventListener('pointerup', up);
    return () => { window.removeEventListener('pointermove', move); window.removeEventListener('pointerup', up); window.clearInterval(timer); };
  }, [hits]);
  const suppressClick = useRef(false);

  // Ctrl/Cmd+A picks everything shown, Escape clears
  useEffect(() => {
    const key = (e: KeyboardEvent) => {
      if ((e.target as HTMLElement).closest('input, textarea')) return;
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'a') { e.preventDefault(); setSel(new Set(files.map((f) => f.id))); }
      if (e.key === 'Escape') setSel(new Set());
    };
    window.addEventListener('keydown', key);
    return () => window.removeEventListener('keydown', key);
  }, [files]);

  const picked = files.filter((f) => sel.has(f.id));
  const bytes = picked.reduce((n, f) => n + f.size, 0);

  const download = () => {
    if (picked.length === 1) { window.location.href = picked[0].url; return; }
    // a plain form post: the browser saves the zip as it streams in, however big it gets
    const form = document.createElement('form');
    form.method = 'POST';
    form.action = '/api/originals/zip';
    const input = document.createElement('input');
    input.type = 'hidden';
    input.name = 'ids';
    input.value = picked.map((f) => f.id).join(',');
    form.appendChild(input);
    document.body.appendChild(form);
    form.submit();
    form.remove();
  };

  return (
    <Stack gap="md" style={{ userSelect: 'none' }}>
      <Group justify="space-between" align="flex-end">
        <div>
          <Title order={2}>Camera originals</Title>
          <Text size="sm" c="dimmed">The files exactly as the camera sent them: no crop, frame or adjustment.</Text>
        </div>
        <SegmentedControl value={kind} onChange={setKind}
          data={[{ value: 'photo', label: 'Photos' }, { value: 'video', label: 'Videos' }, { value: 'all', label: 'Both' }]} />
      </Group>

      <Group justify="space-between" style={{ position: 'sticky', top: 60, zIndex: 5, background: 'var(--mantine-color-body)', padding: '6px 0' }}>
        <Text size="sm">
          {picked.length ? <><b>{picked.length}</b> picked · {mb(bytes)}</> : `${files.length} files`}
        </Text>
        <Group gap="xs">
          <Button variant="default" size="xs" onClick={() => setSel(new Set(files.map((f) => f.id)))} disabled={!files.length}>Pick all</Button>
          <Button variant="default" size="xs" onClick={() => setSel(new Set())} disabled={!picked.length}>Clear</Button>
          <Button size="xs" leftSection={<IconDownload size={16} />} onClick={download} disabled={!picked.length}>
            {picked.length > 1 ? `Download ${picked.length} as zip` : 'Download'}
          </Button>
        </Group>
      </Group>

      <Text size="xs" c="dimmed">
        Click picks one · Ctrl/⌘-click adds or removes · Shift-click picks a range · drag a box around several (hold Ctrl/⌘ or Shift to add)
        · Ctrl/⌘+A picks all · Esc clears
      </Text>

      {isLoading && <Loader />}
      {!isLoading && !files.length && (
        <Alert icon={<IconInfoCircle />} color="gray">No camera originals on the server{kind === 'video' ? ' for videos' : ''}.</Alert>
      )}

      <div onPointerDown={onDown} style={{ minHeight: 200 }}>
        {groups.map((g) => (
          <div key={g.key} style={{ marginBottom: 20 }}>
            <Group gap="xs" mb={6}>
              <Checkbox size="xs"
                checked={g.files.every(({ f }) => sel.has(f.id))}
                indeterminate={g.files.some(({ f }) => sel.has(f.id)) && !g.files.every(({ f }) => sel.has(f.id))}
                onChange={(e) => {
                  const on = e.currentTarget.checked;
                  setSel((s) => { const n = new Set(s); g.files.forEach(({ f }) => (on ? n.add(f.id) : n.delete(f.id))); return n; });
                }} />
              {g.key ? (
                <Text fw={600} size="sm" component={Link} to={`/items/${g.key}`} style={{ color: 'inherit' }}>
                  {ref(g.key)} {g.files[0].f.item_title}
                </Text>
              ) : <Text fw={600} size="sm">Loose shots</Text>}
              {!!g.key && <Badge size="xs" variant="light" color="gray">{g.files[0].f.item_status}</Badge>}
            </Group>
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fill, minmax(150px, 1fr))', gap: 10 }}>
              {g.files.map(({ f, i }) => {
                const on = sel.has(f.id);
                return (
                  <div key={f.id}
                    ref={(el) => { if (el) cards.current.set(f.id, el); else cards.current.delete(f.id); }}
                    onClick={(e) => { if (suppressClick.current) { suppressClick.current = false; return; } click(e, i); }}
                    style={{
                      position: 'relative', borderRadius: 8, overflow: 'hidden', cursor: 'pointer',
                      outline: on ? '3px solid var(--mantine-color-blue-5)' : '1px solid var(--mantine-color-dark-4)',
                      background: on ? 'var(--mantine-color-blue-light)' : 'var(--mantine-color-dark-6)',
                    }}>
                    <div style={{ aspectRatio: '3 / 2', display: 'flex', alignItems: 'center', justifyContent: 'center', background: '#000' }}>
                      {f.thumb
                        ? <img src={f.thumb} loading="lazy" draggable={false} alt={f.name}
                            style={{ width: '100%', height: '100%', objectFit: 'contain', pointerEvents: 'none' }} />
                        : <IconMovie size={40} color="gray" />}
                    </div>
                    <Checkbox size="sm" checked={on} onChange={() => toggle(i)} onClick={(e) => e.stopPropagation()}
                      style={{ position: 'absolute', top: 6, left: 6 }} />
                    <Group justify="space-between" gap={4} px={6} py={4} wrap="nowrap">
                      <Tooltip label={f.name} openDelay={500}>
                        <Text size="xs" truncate>{f.name}</Text>
                      </Tooltip>
                      <Text size="xs" c="dimmed" style={{ whiteSpace: 'nowrap' }}>{mb(f.size)}</Text>
                    </Group>
                  </div>
                );
              })}
            </div>
          </div>
        ))}
      </div>

      {box && (
        <div style={{
          position: 'fixed', pointerEvents: 'none', zIndex: 500,
          left: Math.min(box.x0, box.x1) - window.scrollX, top: Math.min(box.y0, box.y1) - window.scrollY,
          width: Math.abs(box.x1 - box.x0), height: Math.abs(box.y1 - box.y0),
          border: '1px solid var(--mantine-color-blue-4)', background: 'rgba(51, 154, 240, 0.15)',
        }} />
      )}
    </Stack>
  );
}
