#!/bin/bash
# Kubernetes Deployment Script for SentinelARC
set -e

echo "🚀 Deploying SentinelARC to Kubernetes"
echo "=========================================="

# Check if kubectl is available
if ! command -v kubectl &> /dev/null; then
    echo "❌ kubectl is not installed or not in PATH"
    exit 1
fi

# Check if we can connect to cluster
if ! kubectl cluster-info &> /dev/null; then
    echo "❌ Cannot connect to Kubernetes cluster"
    exit 1
fi

echo "✅ Connected to Kubernetes cluster"

# Create namespace if it doesn't exist
kubectl create namespace sentinelarc --dry-run=client -o yaml | kubectl apply -f -
echo "✅ Namespace 'sentinelarc' ready"

# Apply ConfigMap first
echo "📋 Applying ConfigMap..."
kubectl apply -f deploy/k8s-experimental/configmap.yaml -n sentinelarc

# Apply RabbitMQ
echo "🐰 Deploying RabbitMQ..."
kubectl apply -f deploy/k8s-experimental/rabbitmq-deployment.yaml -n sentinelarc

# Wait for RabbitMQ to be ready
echo "⏳ Waiting for RabbitMQ to be ready..."
kubectl wait --for=condition=ready pod -l component=rabbitmq -n sentinelarc --timeout=300s

# Apply Agents
echo "🤖 Deploying Agents..."
kubectl apply -f deploy/k8s-experimental/agents-deployment.yaml -n sentinelarc

# Wait for agents to be ready
echo "⏳ Waiting for agents to be ready..."
kubectl wait --for=condition=ready pod -l component=agents -n sentinelarc --timeout=300s

echo ""
echo "🎉 SentinelARC deployed successfully!"
echo ""
echo "📊 Monitoring Information:"
echo "  - Prometheus metrics: kubectl port-forward svc/prometheus 9090:9090 -n monitoring"
echo "  - Grafana dashboard: kubectl port-forward svc/grafana 3000:3000 -n monitoring"
echo ""
echo "🔍 Useful commands:"
echo "  - View logs: kubectl logs -l app=sentinelarc -n sentinelarc"
echo "  - Get pods: kubectl get pods -n sentinelarc"
echo "  - Describe deployment: kubectl describe deployment <name> -n sentinelarc"
echo ""
echo "🌐 Access Services:"
echo "  - RabbitMQ Management: kubectl port-forward svc/rabbitmq-service 15672:15672 -n sentinelarc"
