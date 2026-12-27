import { withCopy } from '@/i18n/surfaceCopy';
import { lazyPage } from '@/lib/lazyPage';
import { LazyDialog } from '../ui/lazy-dialog';

// The Agents pages carry this dialog and its words; 智能 fetches both when the button is pressed.
const Loaded = lazyPage(() => withCopy('agents', () => import('./GlobalPromptsDialog')).then((module) => module.GlobalPromptsDialog));

export function LazyGlobalPromptsDialog(props: { open: boolean; onClose: () => void }) {
  return (
    <LazyDialog onFailed={props.onClose}>
      <Loaded {...props} />
    </LazyDialog>
  );
}
