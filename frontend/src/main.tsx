import React from 'react';
import { createRoot } from 'react-dom/client';
import AccountGate from './AccountGate';
import { ThemeRoot } from './ThemeRoot';
import './styles.css';
createRoot(document.getElementById('root')!).render(<React.StrictMode><ThemeRoot><AccountGate /></ThemeRoot></React.StrictMode>);
