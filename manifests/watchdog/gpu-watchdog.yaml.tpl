# In-cluster GPU runtime limit, installed by `./bench aws add-gpu`.
# Every 5 minutes: scale any rhcos-gpu-bench GPU MachineSet whose
# rhcos-gpu-bench.io/expires-at annotation is in the past down to 0 replicas.
# Lives in its own namespace so `./bench cleanup` of the benchmark namespace cannot remove it.
apiVersion: v1
kind: Namespace
metadata:
  name: ${WATCHDOG_NAMESPACE}
  labels:
    app.kubernetes.io/part-of: rhcos-gpu-bench
---
apiVersion: v1
kind: ServiceAccount
metadata:
  name: gpu-watchdog
  namespace: ${WATCHDOG_NAMESPACE}
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: rhcos-gpu-bench-gpu-watchdog
  namespace: openshift-machine-api
rules:
  - apiGroups: ["machine.openshift.io"]
    resources: ["machinesets"]
    verbs: ["get", "list", "patch", "update"]
  - apiGroups: ["machine.openshift.io"]
    resources: ["machinesets/scale"]
    verbs: ["get", "patch", "update"]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: rhcos-gpu-bench-gpu-watchdog
  namespace: openshift-machine-api
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: rhcos-gpu-bench-gpu-watchdog
subjects:
  - kind: ServiceAccount
    name: gpu-watchdog
    namespace: ${WATCHDOG_NAMESPACE}
---
apiVersion: batch/v1
kind: CronJob
metadata:
  name: gpu-watchdog
  namespace: ${WATCHDOG_NAMESPACE}
spec:
  schedule: "*/5 * * * *"
  concurrencyPolicy: Forbid
  successfulJobsHistoryLimit: 1
  failedJobsHistoryLimit: 3
  jobTemplate:
    spec:
      backoffLimit: 1
      activeDeadlineSeconds: 240
      template:
        spec:
          serviceAccountName: gpu-watchdog
          restartPolicy: Never
          securityContext:
            runAsNonRoot: true
            seccompProfile:
              type: RuntimeDefault
          containers:
            - name: watchdog
              image: ${CLI_IMAGE}
              securityContext:
                allowPrivilegeEscalation: false
                capabilities:
                  drop: ["ALL"]
              resources:
                requests:
                  cpu: 10m
                  memory: 64Mi
                limits:
                  memory: 256Mi
              command:
                - /bin/bash
                - -c
                - |
                  set -euo pipefail
                  now=$(date -u +%s)
                  oc get machinesets -n openshift-machine-api -l rhcos-gpu-bench.io/gpu=true \
                    -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.metadata.annotations.rhcos-gpu-bench\.io/expires-at}{" "}{.spec.replicas}{"\n"}{end}' |
                  while read -r name expires replicas; do
                    [ -n "$name" ] || continue
                    if [ "${replicas:-0}" = 0 ]; then continue; fi
                    deadline=$(date -u -d "$expires" +%s 2>/dev/null) || { echo "bad expires-at on $name: $expires"; continue; }
                    if [ "$now" -ge "$deadline" ]; then
                      oc scale machineset "$name" -n openshift-machine-api --replicas=0
                      echo "scaled $name to 0: GPU runtime limit $expires reached"
                    else
                      echo "$name: $(( (deadline - now) / 60 )) min left (expires $expires)"
                    fi
                  done
