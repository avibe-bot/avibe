import { Suspense } from 'react';
import { Navigate } from 'react-router-dom';

import { useBots } from '../context/BotsContext';
import { useInstanceAuthorization } from '../context/InstanceAuthorizationContext';
import { LazyMemberHome } from '../routePages';
import { MainBotHome } from './home/MainBotHome';
import { ErrorBoundary } from './ui/error-boundary';

/**
 * The home at `/` (ui/design: home/home/*): one centered group whose last block is the composer.
 * The Owner talks to the main Bot there; a member, who has no Bots, starts a Session in a project.
 */
export const Workbench: React.FC = () => {
  const { capabilities, provisional } = useInstanceAuthorization();
  const { canManage } = useBots();
  // Replayed capabilities may predate a grant; confirm before leaving `/`.
  if (!capabilities.can_chat) return provisional ? null : <Navigate to="/projects" replace />;
  if (canManage) return <MainBotHome />;
  return (
    <ErrorBoundary variant="page" onError={LazyMemberHome.reset}>
      <Suspense fallback={null}>
        <LazyMemberHome />
      </Suspense>
    </ErrorBoundary>
  );
};
