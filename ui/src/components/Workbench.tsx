import { Navigate } from 'react-router-dom';

import { useInstanceAuthorization } from '../context/InstanceAuthorizationContext';
import { MainBotHome } from './home/MainBotHome';

/**
 * The home at `/` (ui/design: home/home/*): one centered group whose last block is the composer.
 * Who manages the instance talks to the main Bot there; a viewer has nothing to say, and lands on the projects.
 */
export const Workbench: React.FC = () => {
  const { capabilities, provisional } = useInstanceAuthorization();
  // Replayed capabilities may predate a grant; confirm before leaving `/`.
  if (!capabilities.can_chat) return provisional ? null : <Navigate to="/projects" replace />;
  return <MainBotHome />;
};
