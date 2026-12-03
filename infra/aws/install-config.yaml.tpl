# Rendered by `./bench aws plan` into clusters/<name>/install-config.yaml.
# Values come from .env and profiles/aws/<profile>.env. Any placeholder without a value aborts rendering.
apiVersion: v1
baseDomain: ${BASE_DOMAIN}
metadata:
  name: ${CLUSTER_NAME}
controlPlane:
  name: master
  replicas: ${CONTROL_COUNT}
  architecture: amd64
  hyperthreading: Enabled
  platform:
    aws:
      type: ${CONTROL_TYPE}
      zones:
        - ${AZ}
      rootVolume:
        size: ${ROOT_GB}
        type: gp3
compute:
  - name: worker
    replicas: ${WORKER_COUNT}
    architecture: amd64
    hyperthreading: Enabled
    platform:
      aws:
        type: ${WORKER_TYPE}
        zones:
          - ${AZ}
        rootVolume:
          size: ${ROOT_GB}
          type: gp3
networking:
  networkType: OVNKubernetes
  clusterNetwork:
    - cidr: 10.128.0.0/14
      hostPrefix: 23
  machineNetwork:
    - cidr: 10.0.0.0/16
  serviceNetwork:
    - 172.30.0.0/16
platform:
  aws:
    region: ${REGION}
    propagateUserTags: true
    userTags:
      Owner: ${OWNER}
      Project: rhcos-gpu-bench
      Purpose: gpu-benchmark-lab
      ExpiresAt: ${EXPIRES_AT}
publish: External
pullSecret: '${PULL_SECRET}'
sshKey: '${SSH_PUBLIC_KEY}'
