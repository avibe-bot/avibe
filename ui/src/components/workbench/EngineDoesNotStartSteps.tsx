import { RotateCcw } from 'lucide-react';
import { useState } from 'react';
import { useTranslation } from 'react-i18next';

import { useInstanceAuthorization } from '../../context/InstanceAuthorizationContext';
import { modelsApi } from '../settings/models/modelsApi';
import { Button } from '../ui/button';
import { OpenModelsStep } from './FailureNextStep';

/** Under a message that waits for an engine which is tried again by itself: for who does not want to wait. The same Retry as
 *  in Models. Whether it came up is said by the line above, which goes or names the next time, so nothing is said here. */
export function EngineDoesNotStartSteps() {
  const { t } = useTranslation();
  const { capabilities } = useInstanceAuthorization();
  const [trying, setTrying] = useState(false);
  return (
    <div className="flex flex-wrap items-center gap-1.5">
      <OpenModelsStep sourceId={null} />
      {capabilities.can_manage_instance && (
        <Button
          type="button"
          size="2xs"
          variant="secondary"
          disabled={trying}
          aria-busy={trying}
          onClick={() => {
            setTrying(true);
            void modelsApi.startRuntime().catch(() => undefined).finally(() => setTrying(false));
          }}
        >
          <RotateCcw />
          {t('common.retry')}
        </Button>
      )}
    </div>
  );
}
