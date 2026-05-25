import React from 'react';
import { BarChart3, TrendingUp, Activity, CheckCircle, XCircle } from 'lucide-react';
import { useQuery } from '../lib/query';
import { apiRequest } from '../lib/api';

type MetricsData = {
  total_jobs?: number;
  completed_jobs?: number;
  failed_jobs?: number;
  running_jobs?: number;
  success_rate?: number;
  total_uploads?: number;
  upload_success_rate?: number;
};

export const LogsPage: React.FC = () => {
  const metricsQuery = useQuery<MetricsData>(
    'analytics:metrics',
    async () => {
      try {
        const response = await apiRequest<{ data?: MetricsData }>('/api/v2/metrics');
        return response.data || {};
      } catch (error) {
        console.error('Failed to fetch metrics:', error);
        return {};
      }
    },
    { staleTime: 10000 }
  );

  const metrics = metricsQuery.data || {};

  return (
    <div className="space-y-6">
      <div>
        <h1 className="heading-1">Analytics</h1>
        <p className="mt-1 text-sm text-slate-500">
          Xem metrics và thống kê về jobs, stages, và uploads.
        </p>
      </div>

      {/* Quick Stats */}
      <div className="grid grid-cols-1 md:grid-cols-4 gap-4">
        <div className="card p-4">
          <div className="flex items-center gap-3">
            <div className="p-2 bg-blue-100 rounded-lg">
              <BarChart3 className="w-5 h-5 text-blue-600" />
            </div>
            <div>
              <p className="text-sm text-slate-500">Total Jobs</p>
              <p className="text-2xl font-semibold">{metrics.total_jobs || 0}</p>
            </div>
          </div>
        </div>

        <div className="card p-4">
          <div className="flex items-center gap-3">
            <div className="p-2 bg-green-100 rounded-lg">
              <CheckCircle className="w-5 h-5 text-green-600" />
            </div>
            <div>
              <p className="text-sm text-slate-500">Completed</p>
              <p className="text-2xl font-semibold">{metrics.completed_jobs || 0}</p>
            </div>
          </div>
        </div>

        <div className="card p-4">
          <div className="flex items-center gap-3">
            <div className="p-2 bg-purple-100 rounded-lg">
              <Activity className="w-5 h-5 text-purple-600" />
            </div>
            <div>
              <p className="text-sm text-slate-500">Running</p>
              <p className="text-2xl font-semibold">{metrics.running_jobs || 0}</p>
            </div>
          </div>
        </div>

        <div className="card p-4">
          <div className="flex items-center gap-3">
            <div className="p-2 bg-red-100 rounded-lg">
              <XCircle className="w-5 h-5 text-red-600" />
            </div>
            <div>
              <p className="text-sm text-slate-500">Failed</p>
              <p className="text-2xl font-semibold">{metrics.failed_jobs || 0}</p>
            </div>
          </div>
        </div>
      </div>

      {/* Success Rate */}
      <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
        <div className="card p-6">
          <div className="flex items-center gap-3 mb-4">
            <TrendingUp className="w-5 h-5 text-green-600" />
            <h2 className="text-lg font-semibold">Job Success Rate</h2>
          </div>
          <div className="text-center">
            <p className="text-4xl font-bold text-green-600">
              {metrics.success_rate !== undefined
                ? `${Math.round(metrics.success_rate * 100)}%`
                : 'N/A'}
            </p>
            <p className="text-sm text-slate-500 mt-2">
              {metrics.completed_jobs || 0} completed / {metrics.total_jobs || 0} total
            </p>
          </div>
        </div>

        <div className="card p-6">
          <div className="flex items-center gap-3 mb-4">
            <TrendingUp className="w-5 h-5 text-blue-600" />
            <h2 className="text-lg font-semibold">Upload Success Rate</h2>
          </div>
          <div className="text-center">
            <p className="text-4xl font-bold text-blue-600">
              {metrics.upload_success_rate !== undefined
                ? `${Math.round(metrics.upload_success_rate * 100)}%`
                : 'N/A'}
            </p>
            <p className="text-sm text-slate-500 mt-2">
              {metrics.total_uploads || 0} total uploads
            </p>
          </div>
        </div>
      </div>

      {/* Info Card */}
      <div className="card p-6 bg-slate-50">
        <h2 className="text-lg font-semibold mb-4">Về Analytics</h2>
        <p className="text-sm text-slate-600 mb-4">
          Trang này hiển thị metrics cơ bản từ Redis. Dữ liệu được tự động refresh mỗi 10 giây.
        </p>
        <ul className="list-disc list-inside space-y-2 text-sm text-slate-700">
          <li><strong>Total Jobs:</strong> Tổng số jobs trong hệ thống</li>
          <li><strong>Completed:</strong> Jobs đã hoàn thành thành công</li>
          <li><strong>Running:</strong> Jobs đang xử lý</li>
          <li><strong>Failed:</strong> Jobs thất bại</li>
          <li><strong>Success Rate:</strong> Tỷ lệ jobs thành công</li>
        </ul>
      </div>
    </div>
  );
};
