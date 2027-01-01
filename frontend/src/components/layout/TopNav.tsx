import React, { useEffect, useMemo, useState } from 'react';
import { Menu } from 'react-feather';
import { useAuth } from '../../auth/AuthContext';
import { AdminService, getTenantId, setTenantId as persistTenantId, subscribeTenantId } from '../../client';
import { ConsoleStatus, statusClass } from '../../lib/consoleUtils';
import './TopNav.css';

interface TenantOption {
  id: string;
  label: string;
}

interface TopNavProps {
  mode?: string | null;
  diagnosticSource?: 'admin' | 'public' | 'unavailable';
  diagnosticStatus?: ConsoleStatus;
  isMobileNavOpen?: boolean;
  onMenuClick?: () => void;
}

const TopNav: React.FC<TopNavProps> = ({
  mode,
  diagnosticSource = 'unavailable',
  diagnosticStatus = 'unknown',
  isMobileNavOpen = false,
  onMenuClick,
}) => {
  const { user, logout } = useAuth();
  const [tenantId, setTenantId] = useState(getTenantId());
  const [tenantOptions, setTenantOptions] = useState<TenantOption[] | null>(null);

  useEffect(() => subscribeTenantId(() => setTenantId(getTenantId())), []);

  useEffect(() => {
    let cancelled = false;

    async function loadTenantOptions() {
      if (!user) {
        if (!cancelled) {
          setTenantOptions([]);
        }
        return;
      }

      // The initial token supplies a role. Tenant entitlements arrive with /auth/me.
      if (user.tenantIds === undefined && user.canAccessAllTenants === undefined) {
        setTenantOptions(null);
        return;
      }

      if (user.canAccessAllTenants) {
        try {
          const response = await AdminService.listTenants();
          if (cancelled) {
            return;
          }
          setTenantOptions(
            (response.tenants || []).map((tenant) => ({
              id: tenant.tenant_id,
              label: tenant.name || tenant.tenant_id,
            })),
          );
          return;
        } catch {
          if (cancelled) {
            return;
          }
        }
      }

      if (!cancelled) {
        setTenantOptions(
          (user.tenantIds || []).map((value) => ({ id: value, label: value })),
        );
      }
    }

    loadTenantOptions();
    return () => {
      cancelled = true;
    };
  }, [user]);

  useEffect(() => {
    // While entitlements load, retain the selected tenant for the first
    // authenticated overview request. Only a resolved empty list clears it.
    if (tenantOptions === null) return;
    if (!tenantOptions.length) {
      if (tenantId) {
        persistTenantId('');
        setTenantId('');
      }
      return;
    }

    const optionIds = new Set(tenantOptions.map((option) => option.id));
    if (tenantId && optionIds.has(tenantId)) {
      return;
    }

    const nextTenantId = tenantOptions[0].id;
    persistTenantId(nextTenantId);
    setTenantId(nextTenantId);
  }, [tenantId, tenantOptions]);

  const sortedTenantOptions = useMemo(
    () => [...(tenantOptions ?? [])].sort((left, right) => left.label.localeCompare(right.label)),
    [tenantOptions],
  );

  const handleTenantApply = () => {
    persistTenantId(tenantId);
    window.location.reload();
  };

  return (
    <div className="top-nav">
      <div className="top-nav__status">
        {onMenuClick && (
          <button
            type="button"
            className="mobile-menu-button"
            aria-label={isMobileNavOpen ? 'Close navigation' : 'Open navigation'}
            aria-expanded={isMobileNavOpen}
            aria-controls="primary-navigation"
            onClick={onMenuClick}
          >
            <Menu size={20} aria-hidden="true" />
          </button>
        )}
        <div className="logo">Phoenix Operator Console</div>
        <span className={`env-badge env-badge--${String(mode || 'UNKNOWN').toLowerCase()}`}>
          {String(mode || 'UNKNOWN').toUpperCase()}
        </span>
        <span className={statusClass(diagnosticStatus)}>
          {diagnosticSource === 'admin' ? 'Admin diagnostics' : diagnosticSource === 'public' ? 'Public reachability only' : 'Diagnostics unavailable'}
        </span>
      </div>
      <div className="tenant-selector">
        {sortedTenantOptions.length > 0 ? (
          <>
            <select
              aria-label="Tenant"
              value={tenantId}
              onChange={(event) => setTenantId(event.target.value)}
            >
              {sortedTenantOptions.map((option) => (
                <option key={option.id} value={option.id}>
                  {option.label}
                </option>
              ))}
            </select>
            <button type="button" onClick={handleTenantApply}>
              Apply Tenant
            </button>
          </>
        ) : (
          <span className="tenant-hint">No tenant entitlements</span>
        )}
      </div>
      <div className="user-menu">
        <span>{user?.email || 'User'}</span>
        <span className="role-badge">{user?.role || 'viewer'}</span>
        <button type="button" onClick={logout}>
          Logout
        </button>
      </div>
    </div>
  );
};

export default TopNav;
